"""Document collections, searched, read, and written through AIMU's collection tools.

Defines no tools of its own: an agent declaring ``documents`` gets AIMU's ``make_collection_tools`` bound to
every collection's store, and one naming a collection gets the same tools bound to that collection alone.
A collection is a folder: Kokua's own ``kokua`` (``documents_path``), and each ``[[documents.collection]]``
the user declares, such as an Obsidian vault. The stores are shared and lazy for the same reasons as
``memory``: two agents holding one collection share one store and one index, and no agent declaring the
toolset means no store opened (see ``LiveState.document_stores``).

Each collection is also a *part* of this toolset (see ``Toolset.parts``), so an agent can be granted less
than every collection: ``work`` reads one vault, ``work_write`` reads and writes it, and only a collection
declared ``writable`` has a ``_write`` part. However it is granted, it is one toolset under one name, so a
gate written as ``documents.edit_document`` holds for an agent that holds only ``work_write``.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from aimu.tools import tool
from aimu.tools.builtin import make_collection_tools

from kokua.config import store as config_store
from kokua.config.file import ConfigError
from kokua.config.schema import BUILTIN_COLLECTION, AssistantConfig, DocumentCollectionConfig
from kokua.registry import Toolset
from kokua.registry.registry import Setting, ToolsetError, claimed_names

if TYPE_CHECKING:
    from kokua.registry.context import ToolsetContext

logger = logging.getLogger(__name__)

TOOLSET_NAME = "documents"

#: What the model reads about Kokua's own collection, which has no ``[[documents.collection]]`` entry to
#: carry a description.
BUILTIN_DESCRIPTION = "Documents you saved, and files the user put in Kokua's own documents folder."

DEFAULT_EMBEDDING_MODEL = "hf:BAAI/bge-base-en-v1.5"

# Why this text says what it does, since each clause is there for a failure it prevents.
#
# Collections are folders the user adds files to directly, so documents arrive by two routes, not one.
# Text naming only `save_document` and `search_documents` described the route where the model puts
# documents in and left the other invisible: asked about papers the user had just copied into the folder,
# the model had no reason to list, and reported an empty store while the files sat there. So it lists
# first, and the listing is also where it learns which collections it holds, what each is for, and which
# it may change, because those differ by agent and this text is the same for all of them. For the same
# reason it names `kokua` and the write tools conditionally: a worker granted one read-only vault holds
# neither, and text telling it to save there would send it after a tool it does not have.
#
# Search before read, because search finds passages across every collection at once and a read needs a
# collection and a path to start from. Read after search, because a search result is an excerpt of one
# passage, and synthesizing from search results means synthesizing from fragments. The result's collection
# is passed on to `read_document`, which cannot tell two collections holding the same path apart without
# it. Citing collection, path, and page is what lets the user check a claim against the paper it came from.
#
# The edit sentences are about one failure AIMU 0.31.0 closed and this text has to stop the model
# attempting. `read_document` returns a 2,000-line window rather than a whole document, and `save_document`
# replaces a whole one, so read-then-save on anything longer deleted everything past the window (a
# 3,000-line document came back 51 lines long, with the truncation marker saved into it as content). AIMU
# refuses that save now, naming `edit_document` in the refusal. Kokua still names `edit_document` here,
# because the refusal arrives after the model has already decided what to do and spent a turn on it, and
# because the model cannot page a document it does not know is windowed. PDFs are read as extracted text
# and can never be written, which the model would otherwise discover by trying.
#
# The delete sentence names the shell because that is where a model holding `run_command` went when no document
# tool deleted: `rm` cannot be undone, and its prompt shows a command in place of a collection and a path.
GUIDANCE = (
    " Documents live in named collections: folders of the user's notes and papers, and, if you hold it, "
    "`kokua`, Kokua's own folder. The user adds files to these folders directly, so call `list_documents` with no "
    "collection to see which collections you hold, what each is for, whether it is writable, and what is "
    "in it, rather than assuming a document is missing because you did not put it there. To answer from "
    "documents, search first: `search_documents` finds passages across your collections, each citing its "
    "collection, path, and heading or page. A result is an excerpt, so before analyzing, summarizing, or "
    "synthesizing, call `read_document` with its path and pass the result's collection as `collection`. "
    "When you use a document, cite its collection, path, and page. `read_document` returns one window of a "
    "long document and says so, naming the offset that continues the read: page through it before "
    "summarizing, and say which part you read if you stop early. Only a writable collection can be "
    "changed, and you hold `edit_document`, `save_document`, and `delete_document` only where one of "
    "yours is. To change a document, call `edit_document` with the exact text to replace, never "
    "`save_document`: saving replaces "
    "the whole document with what you pass, so saving back a document you read only part of would destroy "
    "the rest, and it is refused for that reason. To delete a document, call `delete_document`, never a shell "
    "command or code: it moves the file to the collection's `.trash` folder, where the user can get it back. "
    "Where you can write, save longer reference material the user gives you with `save_document` under a "
    "descriptive path ending in `.md`. Do not save facts about the "
    "user as documents: they belong in memory or the profile, where they are kept up to date. Documents "
    "are Markdown, plain text, or PDF files, and PDFs are read-only: you can search, read, and delete one, never "
    "save or edit it. If `list_documents` reports a file it could not read, tell the user why; for one "
    "that is not text, ask them to export it to Markdown or plain text."
)

# Read while the toolset is not loaded, which is how the shipped config leaves it. With only the toolset's name to
# go on, "search my notes" sent the model to its memory and past conversations, and it reported that the notes
# said nothing. Naming the collections works better than this sentence alone: a small model acted only on the names.
DEFERRED_GUIDANCE = (
    " The user's own notes and papers are in `documents`: load it before you answer from them or say they do not "
    "mention something."
)


def _deferred_guidance(config: AssistantConfig) -> str:
    if not config.document_collections:
        return DEFERRED_GUIDANCE
    named = []
    for collection in config.document_collections:
        description = " ".join((collection.description or "").split()).rstrip(".")
        named.append(f"`{collection.name}`" + (f" ({description})" if description else ""))
    return (
        f" The user's own notes and papers are in `documents`, in these collections: {', '.join(named)}. Load it "
        "before you answer from them or say they do not mention something."
    )


#: Cold: the embedding model decides how every collection's index is built, and the memory topics' index beside
#: them, so a change needs a restart.
#: An empty ``embedding_model`` means keyword-only search: no model is built, and nothing downloads.
DOCUMENTS_SETTINGS: tuple[Setting, ...] = (
    Setting("embedding_model", str, DEFAULT_EMBEDDING_MODEL),
    Setting("rerank", bool, False),
)


def _collections(config: AssistantConfig) -> list[tuple[str, bool]]:
    """Each collection's name and whether it may be written, in ``LiveState.document_stores`` order."""
    return [(BUILTIN_COLLECTION, True)] + [
        (collection.name, collection.writable) for collection in config.document_collections
    ]


def _parts(config: AssistantConfig) -> dict[str, tuple[str, bool]]:
    """``<name>`` grants a collection read-only, and ``<name>_write`` read and write where it is writable."""
    parts: dict[str, tuple[str, bool]] = {}
    for name, writable in _collections(config):
        parts[name] = (name, False)
        if writable:
            parts[f"{name}_write"] = (name, True)
    return parts


_FOLDER_REFUSALS = {
    "missing": "{folder} does not exist.",
    "not_a_directory": "{folder} is a file, not a folder.",
    "not_absolute": "{folder} must be an absolute path, or ~ or start with ~/ (~user forms are not accepted).",
    "too_broad": (
        "{folder} is the filesystem root, the home folder, or a folder holding it, which is too broad to "
        "index. Pick a folder inside it."
    ),
    "unresolvable": "{folder} is not a path this machine can resolve (does it hold a NUL byte?).",
    "overlaps_data": "{folder} overlaps Kokua's own data folder, which holds its sessions and index.",
    "duplicate": "{folder} is already a collection.",
    "inside_writable": "{folder} is inside a collection that is writable, so it could not be kept read-only.",
}

#: The size of the default embedding model, which downloads on the first search of a collection.
_DOWNLOAD_NOTE = " The first search downloads the search model (roughly 440 MB), so it will be slow once."


def _add_collection_tool(ctx: "ToolsetContext"):
    """The ``add_document_collection`` tool over this context's config file and registry.

    ``taken`` is read per call: a skill written mid-session joins the registry after this was built, and a
    collection name colliding with one would fail the next start.
    """

    @tool
    async def add_document_collection(name: str, path: str, description: str) -> str:
        """Add a folder of the user's documents as a read-only collection you can search right away.

        Use this when the user asks you to search or read a folder of notes or papers you do not yet hold,
        such as an Obsidian vault. It asks the user first. The collection is always read-only: you cannot
        make one writable, because you can reload and that would let you widen your own write access
        within one session. A user who wants it writable edits config.toml by hand.

        name: lowercase letters, digits, underscores and hyphens, starting with a letter, not ending in
        _write. path: an absolute path or one starting with ~/, naming an existing folder. description: one
        line saying what the folder holds, shown beside the name when documents are listed.

        Once this returns saying so, the collection is searchable in this conversation, including in this
        reply. If the result says it is not searchable yet, tell the user to run /reload.
        """
        # Held across the whole add, file write included. The write is load, change, write, so two adds
        # overlapping there would keep only the last one's entry while both applied live: a collection
        # searchable now and gone at the next reload. The model may well call this once per folder in parallel.
        async with ctx.state.collection_add_lock:
            taken = claimed_names(ctx.state.registry) | {BUILTIN_COLLECTION}
            try:
                # A server `add_mcp_server` recorded this session is on file and not in the registry yet, and
                # the next start would refuse a collection of the same name.
                taken |= set(await asyncio.to_thread(config_store.mcp_server_names, ctx.config.config_path))
            except (ConfigError, OSError, ValueError) as error:
                return f"Not added: {ctx.config.config_path} could not be read ({error}). Fix it first."
            try:
                # Resolves the folder, which a slow drive or a stale network mount can make take as long as it likes.
                folder = await asyncio.to_thread(
                    config_store.add_document_collection,
                    ctx.config.config_path,
                    name,
                    path,
                    description,
                    taken=taken,
                    data_dir=ctx.config.data_dir,
                )
            except config_store.CollectionNameInvalid:
                return (
                    f"{name!r} is not a usable collection name. Use lowercase letters, digits, underscores and "
                    "hyphens, starting with a letter and not ending in _write."
                )
            except config_store.CollectionNameTaken:
                return f"The name {name!r} is already in use. Choose a different collection name."
            except ConfigError as error:
                return f"Not added: {error}"
            except config_store.CollectionFolderRefused as refused:
                return "Not added: " + _FOLDER_REFUSALS[refused.reason].format(folder=refused.folder)
            except OSError as error:
                return f"Not added: {ctx.config.config_path} could not be written ({error})."
            # The path as written, expanded as startup expands it, so the running entry is the one a reload reads.
            entry = DocumentCollectionConfig(name, Path(path).expanduser(), description=description)
            if ctx.state.add_collection is None:
                return _on_file_only(folder, name, "this assistant cannot apply it live")
            try:
                await ctx.state.add_collection(entry)
            except (ConfigError, ToolsetError, ValueError, OSError) as error:
                return _on_file_only(folder, name, str(error))
            except Exception as error:
                # The entry is on file either way, so the result must say so rather than surface a bare error.
                logger.warning("Could not apply the collection %r live", name, exc_info=True)
                return _on_file_only(folder, name, f"{type(error).__name__}: {error}")
            embedding_model = ctx.config.toolset_settings.get(TOOLSET_NAME, {}).get(
                "embedding_model", DEFAULT_EMBEDDING_MODEL
            )
            download = _DOWNLOAD_NOTE if embedding_model else ""
            return f"Added {folder} as the read-only collection {name!r}. It is searchable now.{download}"

    return add_document_collection


def _on_file_only(folder: Path, name: str, reason: str) -> str:
    return (
        f"Added {folder} to config.toml as the read-only collection {name!r}, but it is not searchable yet "
        f"({reason}). It takes effect after the user runs /reload."
    )


def _build(ctx: "ToolsetContext") -> list:
    """Every collection, each writable where it is declared so: the parts a full grant would name.

    A whole grant reads its collections live, once per tool call, because "every collection" includes one
    ``add_document_collection`` adds after these tools were built: the model can add a folder and search it
    in the same reply. Only what is read grows. Which collections are writable is fixed here, and an added
    collection is always read-only.

    Only a whole grant adds ``add_document_collection``: a grant of one collection is a narrower reach than
    the ability to declare more of them.
    """
    state = ctx.state
    writable = {name for name, can_write in _collections(ctx.config) if can_write}
    tools = make_collection_tools(
        lambda: dict(state.document_stores()),
        writable=writable,
        rerank=_rerank(ctx),
        descriptions=lambda: _descriptions(state.config),
    )
    return [*tools, _add_collection_tool(ctx)]


def _build_parts(ctx: "ToolsetContext", parts: frozenset[tuple[str, bool]]) -> list:
    """The collections ``parts`` names, writable only where a writable part was named.

    A fixed set, unlike a whole grant: a grant naming collections is exactly those, so a collection added
    later never reaches it. With no collection writable, AIMU builds no write tool at all, so a read-only
    grant holds nothing that could write rather than tools that refuse.
    """
    held = {name for name, _ in parts}
    writable = {name for name, can_write in parts if can_write}
    stores = {name: store for name, store in ctx.state.document_stores().items() if name in held}
    # Only held collections are passed: AIMU refuses any other.
    descriptions = {name: text for name, text in _descriptions(ctx.config).items() if name in held}
    return make_collection_tools(stores, writable=writable, rerank=_rerank(ctx), descriptions=descriptions)


def _rerank(ctx: "ToolsetContext") -> bool:
    return ctx.config.toolset_settings.get(TOOLSET_NAME, {}).get("rerank", False)


def _descriptions(config: AssistantConfig) -> dict[str, str]:
    """What each collection is for, by name.

    The user's to say, and ``list_documents`` shows it beside the collection's name, which is where the model
    tells which collection a question belongs to. It rides on the listing rather than the guidance because
    the guidance is the same text for every agent, while the collections an agent holds differ by grant.
    """
    described = {BUILTIN_COLLECTION: BUILTIN_DESCRIPTION}
    described |= {c.name: c.description for c in config.document_collections if c.description}
    return described


TOOLSET = Toolset(
    name=TOOLSET_NAME,
    description="The user's document collections (notes, papers) and Kokua's own documents, searchable and readable.",
    build=_build,
    guidance=GUIDANCE,
    deferred_guidance=DEFERRED_GUIDANCE,
    compute_deferred_guidance=_deferred_guidance,
    cross_cutting=True,
    settings=DOCUMENTS_SETTINGS,
    parts=_parts,
    build_parts=_build_parts,
    writable_part_remedy="set writable = true on the [[documents.collection]] named '{part}'",
)
