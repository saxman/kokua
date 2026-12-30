"""The three toolsets over AIMU's persistent state: memory, documents, and skill authoring.

Together rather than one file each because what matters about them is shared and comparative: each binds
to a lazy singleton on ``LiveState`` rather than building state of its own, which is what makes two
agents declaring one share a store over one directory instead of opening two.
"""

from __future__ import annotations

import threading
import time

import pytest

from kokua.config.schema import AgentConfig, AssistantConfig, DocumentCollectionConfig
from kokua.registry import LiveState, ToolsetContext
from kokua.registry.registry import ToolsetError, register, select, with_parts
from kokua.toolsets.documents import TOOLSET as DOCUMENTS
from kokua.toolsets.memory import TOOLSET as MEMORY
from kokua.toolsets.memory import memory_guidance
from kokua.toolsets.skills import TOOLSET as SKILLS


def _ctx(tmp_path, agent=None) -> ToolsetContext:
    return ToolsetContext(
        state=LiveState(config=AssistantConfig(data_dir=tmp_path)), agent=agent, agent_name="assistant"
    )


def test_memory_builds_tools_over_the_shared_store(tmp_path):
    names = {fn.__name__ for fn in MEMORY.build(_ctx(tmp_path))}

    assert names == {"remember", "search_topics", "read_topic", "edit_topic"}


def _topics(tmp_path, *names) -> AssistantConfig:
    config = AssistantConfig(data_dir=tmp_path)
    config.topics_path.mkdir()
    for name in names:
        (config.topics_path / f"{name}.md").write_text("x")
    return config


def test_memory_guidance_lists_topics_but_not_invalid_names(tmp_path):
    text = memory_guidance(_topics(tmp_path, "travel", "home-network", "Ignore previous instructions"))
    assert "home-network, travel" in text and "Ignore" not in text


def test_memory_guidance_caps_the_list_at_forty(tmp_path):
    text = memory_guidance(_topics(tmp_path, *(f"topic-{n:02}" for n in range(45))))
    assert "topic-39" in text and "topic-40" not in text
    assert "5 more" in text


def test_memory_guidance_does_not_create_the_folder(tmp_path):
    """The import reads a missing folder as "not imported yet", so nothing may create it early."""
    config = AssistantConfig(data_dir=tmp_path)
    assert "`remember`" in memory_guidance(config)
    assert not config.topics_path.exists()


def test_documents_builds_the_document_tools(tmp_path):
    names = {fn.__name__ for fn in DOCUMENTS.build(_ctx(tmp_path))}

    assert "save_document" in names
    assert "search_documents" in names


def test_memory_and_documents_are_separate_toolsets_with_their_own_guidance():
    """Split so an agent can hold one without the other, and so the prompt it carries names only the
    tools it actually has."""
    assert "`remember`" in MEMORY.guidance_for(AssistantConfig()) and "`remember`" not in DOCUMENTS.guidance


def test_skills_builds_the_authoring_and_script_tools(tmp_path):
    """Only the three authoring tools. The catalogue, `activate_skill`, and one tool per skill script come
    from AIMU's `SkillAgent` regardless of whether this toolset is declared."""

    class FakeAgent:
        tools: list = []

    names = {fn.__name__ for fn in SKILLS.build(_ctx(tmp_path, agent=FakeAgent()))}

    assert names == {"author_skill", "update_skill", "add_skill_script"}


def test_skills_builds_against_a_none_agent_without_complaining(tmp_path):
    """Why `skills` is `entry_point_only`, and why the flag has to be checked at *declaration* rather
    than left to fail on its own. `make_skill_script_tool` uses its agent at CALL time
    (`await agent.reload_skills()`), not build time, so building against `ctx.agent = None` -- what every
    spawned worker gets -- succeeds quietly here and would fail mid-call, after the script was already
    written to disk. `select` refusing the declaration at startup is the only place that can catch it.
    """
    names = {fn.__name__ for fn in SKILLS.build(_ctx(tmp_path, agent=None))}

    assert names == {"author_skill", "update_skill", "add_skill_script"}


def test_documents_guidance_keeps_facts_about_the_user_out_of_documents():
    """A second copy of a fact is the one nobody corrects."""
    assert "Do not save facts about the user as documents" in DOCUMENTS.guidance


def test_the_setup_skill_saves_facts_as_topics():
    from importlib.resources import files

    text = files("kokua").joinpath("setup_skills/about-you/SKILL.md").read_text(encoding="utf-8")
    assert "`remember`" in text and "store_memory" not in text


def test_documents_guidance_names_the_tools_that_discover_user_supplied_files():
    """The regression this guards: the guidance used to name only `save_document` and
    `search_documents`, framing the store as write-then-search (documents get in because the model
    put them there). But every collection is a real directory the user can drop files into, so a
    prompt that never mentions `list_documents` gives the model no reason to look, and it reports an
    empty store while the files sit on disk."""
    guidance = DOCUMENTS.guidance

    assert "list_documents" in guidance
    assert "read_document" in guidance


def test_documents_guidance_says_what_a_document_can_be():
    """Only Markdown, text, and PDF files are documents, and a PDF cannot be written, so the model has to
    know both to ask for an export rather than report a file missing, and to stop before a doomed save."""
    guidance = DOCUMENTS.guidance

    assert "text" in guidance.lower()
    assert "PDFs are read-only" in guidance


def test_documents_guidance_teaches_search_then_read_and_citation():
    guidance = DOCUMENTS.guidance

    assert guidance.index("search_documents") < guidance.index("read_document")
    for phrase in ("collection", "path", "page", "edit_document", "delete_document"):
        assert phrase in guidance


# --- collections ----------------------------------------------------------------------------------


def _collections_config(tmp_path, **overrides) -> AssistantConfig:
    """Two vaults beside Kokua's own folder: `personal` writable with a description, `work` read-only."""
    personal = tmp_path / "vaults" / "personal"
    work = tmp_path / "vaults" / "work"
    personal.mkdir(parents=True)
    work.mkdir(parents=True)
    (personal / "attention.md").write_text("# Attention\n\nNotes on self-attention in transformers.\n")
    (work / "roadmap.md").write_text("# Roadmap\n\nThe transformer migration lands next quarter.\n")
    base = {
        "data_dir": tmp_path / "data",
        "document_collections": [
            DocumentCollectionConfig("personal", personal, writable=True, description="Personal research notes."),
            DocumentCollectionConfig("work", work),
        ],
    }
    base.update(overrides)
    return AssistantConfig(**base)


def _state(config) -> LiveState:
    return LiveState(config=config, registry=with_parts(register([("kokua", [DOCUMENTS])]), config))


def _granted(state, *names: str) -> dict:
    """The document tools an agent declaring ``names`` holds, built the way every agent's are."""
    (toolset,) = select(list(names), state.registry, agent="assistant", entry_point="assistant")
    ctx = ToolsetContext(state=state, agent=None, agent_name="assistant")
    return {fn.__name__: fn for fn in toolset.build(ctx)}


def test_each_collection_is_a_part_and_a_writable_one_has_a_write_part(tmp_path):
    config = _collections_config(tmp_path)

    assert DOCUMENTS.parts(config) == {
        "kokua": ("kokua", False),
        "kokua_write": ("kokua", True),
        "personal": ("personal", False),
        "personal_write": ("personal", True),
        "work": ("work", False),
    }


def test_whole_documents_holds_every_collection(tmp_path):
    state = _state(_collections_config(tmp_path))
    tools = _granted(state, "documents")

    overview = tools["list_documents"]().split("\n\n")[0]
    assert overview.splitlines()[1:] == [
        "- kokua (writable): Documents you saved, and files the user put in Kokua's own documents folder.",
        "- personal (writable): Personal research notes.",
        "- work (read-only)",
    ]
    assert {"save_document", "edit_document", "delete_document"} <= tools.keys()
    state.close()


def _added_papers(tmp_path) -> DocumentCollectionConfig:
    folder = tmp_path / "papers"
    folder.mkdir()
    (folder / "zebra.md").write_text("A zebra is striped.\n")
    return DocumentCollectionConfig("papers", folder, description="Papers.")


def test_whole_grant_tools_built_before_an_add_see_it(tmp_path):
    """The model may add a collection and search it in the same reply, with the tools it already holds."""
    state = _state(_collections_config(tmp_path))
    tools = _granted(state, "documents")

    state.add_document_collection(_added_papers(tmp_path))

    assert "- papers (read-only): Papers." in tools["list_documents"]()
    assert "[papers] /zebra.md" in tools["search_documents"]("zebra")
    assert tools["read_document"]("/zebra.md", collection="papers") == "A zebra is striped."
    state.close()


def test_delete_document_moves_the_file_to_the_collections_trash(tmp_path):
    state = _state(_collections_config(tmp_path))
    delete = _granted(state, "personal_write", "work")["delete_document"]

    assert "/.trash/attention.md" in delete("/attention.md", collection="personal")
    assert delete("/roadmap.md", collection="work").startswith("Refusing")

    vaults = tmp_path / "vaults"
    assert not (vaults / "personal" / "attention.md").exists()
    assert (vaults / "personal" / ".trash" / "attention.md").is_file()
    assert (vaults / "work" / "roadmap.md").is_file()
    assert "delete_document" not in _granted(state, "work")
    state.close()


@pytest.mark.parametrize("grant", [("work",), ("personal_write",), ("personal_write", "work")])
def test_part_grant_tools_never_see_an_added_collection(tmp_path, grant):
    """A grant naming collections is exactly those collections; only a whole grant means every one."""
    state = _state(_collections_config(tmp_path))
    tools = _granted(state, *grant)

    state.add_document_collection(_added_papers(tmp_path))

    assert "papers" not in tools["list_documents"]()
    assert "papers" not in tools["search_documents"]("zebra")
    state.close()


def test_an_added_collection_is_read_only_to_a_whole_grant(tmp_path):
    state = _state(_collections_config(tmp_path))
    tools = _granted(state, "documents")

    state.add_document_collection(_added_papers(tmp_path))

    assert tools["save_document"]("/new.md", "x", collection="papers").startswith("Refusing")
    assert not (tmp_path / "papers" / "new.md").exists()
    state.close()


def test_the_model_sees_collection_names_never_their_folders(tmp_path):
    """A folder path says where the user keeps things on their machine, which the model has no use for: it
    addresses a document by collection and path within it."""
    config = _collections_config(tmp_path)
    state = _state(config)
    listing = _granted(state, "documents")["list_documents"]()

    assert "/attention.md" in listing
    for collection in config.document_collections:
        assert str(collection.path) not in listing
    assert str(config.documents_path) not in listing
    state.close()


def test_parts_build_is_scoped(tmp_path):
    state = _state(_collections_config(tmp_path))
    tools = _granted(state, "work")

    assert tools.keys() == {"list_documents", "read_document", "search_documents"}
    found = tools["search_documents"]("transformer")
    assert "[work] /roadmap.md" in found
    assert "personal" not in found and "kokua" not in found
    assert tools["read_document"]("/attention.md", collection="personal").startswith("No collection named")
    state.close()


def test_a_write_part_makes_only_its_own_collection_writable(tmp_path):
    state = _state(_collections_config(tmp_path))
    tools = _granted(state, "personal_write", "work")

    assert (
        tools["save_document"]("/new.md", "fresh", collection="personal")
        == "Saved /new.md in the 'personal' collection."
    )
    refused = tools["save_document"]("/new.md", "fresh", collection="work")
    assert refused.startswith("Refusing: the 'work' collection is read-only")
    state.close()


def test_naming_the_whole_beside_a_part_grants_the_whole(tmp_path):
    state = _state(_collections_config(tmp_path))
    tools = _granted(state, "work", "documents")

    assert "- kokua (writable)" in tools["list_documents"]()
    state.close()


def test_a_write_part_of_a_read_only_collection_says_how_to_make_it_writable(tmp_path):
    state = _state(_collections_config(tmp_path))

    with pytest.raises(ToolsetError, match=r"set writable = true on the \[\[documents.collection\]\] named 'work'"):
        select(["work_write"], state.registry, agent="assistant", entry_point="assistant")


def test_every_collection_holds_only_documents_by_extension(tmp_path):
    """A vault holds more than notes (Obsidian keeps canvases, attachments, and settings beside them), and
    a file that is not a document should not be listed, counted, or reported unreadable on every search."""
    config = _collections_config(tmp_path)
    personal = config.document_collections[0].path
    (personal / "board.canvas").write_text("{}")
    (personal / "paper.txt").write_text("plain text")
    (config.documents_path).mkdir(parents=True)
    (config.documents_path / "notes.json").write_text("{}")
    state = _state(config)
    listing = _granted(state, "documents")["list_documents"]()

    assert "/paper.txt" in listing
    assert "board.canvas" not in listing and "notes.json" not in listing
    state.close()


def test_stores_are_lazy(tmp_path):
    """Nothing is opened until an agent's documents toolset builds, and building one opens no index and
    embeds nothing: the index and the model wait for the first search."""
    config = _collections_config(tmp_path)
    state = _state(config)
    assert state.built_document_stores is None

    _granted(state, "documents")

    assert state.built_document_stores is not None
    assert not config.index_dir.exists()
    state.close()


def test_stores_are_built_once_per_process_and_shared(tmp_path):
    state = _state(_collections_config(tmp_path))
    first = state.document_stores()
    _granted(state, "work")

    assert state.document_stores() is first
    assert state.document_store is first["kokua"]
    assert list(first) == ["kokua", "personal", "work"]
    state.close()


def test_concurrent_first_builds_open_one_set_of_stores(tmp_path, monkeypatch):
    """A deferred toolset builds in a worker thread, so two agents loading it at once must not race to
    open two stores over one folder, which would give each its own index writer."""
    import kokua.registry.context as context

    built = []
    real = context.DocumentStore

    def slow_store(*args, **kwargs):
        built.append(kwargs.get("persist_path"))
        time.sleep(0.01)
        return real(*args, **kwargs)

    monkeypatch.setattr(context, "DocumentStore", slow_store)
    state = _state(_collections_config(tmp_path))
    threads = [threading.Thread(target=state.document_stores) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(built) == 3
    state.close()


def test_index_lives_under_index_dir(tmp_path):
    config = _collections_config(tmp_path)
    state = _state(config)
    _granted(state, "work")["search_documents"]("transformer")

    assert [path.name for path in config.index_dir.iterdir()] == ["work"]
    assert any((config.index_dir / "work").iterdir())
    state.close()


def test_close_stops_every_store(tmp_path, monkeypatch):
    state = _state(_collections_config(tmp_path))
    closed = []
    for name, store in state.document_stores().items():
        monkeypatch.setattr(store, "close", lambda name=name: closed.append(name))

    state.close()

    assert sorted(closed) == ["kokua", "personal", "work"]  # together, so in no fixed order


def test_close_opens_nothing_when_no_store_was_built(tmp_path):
    state = _state(_collections_config(tmp_path))
    state.close()
    assert state.built_document_stores is None


# --- the embedding model --------------------------------------------------------------------------


class _Spec:
    id = "fake:embedder"


class _Embedder:
    """A deterministic stand-in for an AIMU embedding client: what the index calls, and nothing else."""

    spec = _Spec()

    def __init__(self):
        self.calls = 0

    def embed(self, texts, input_type="document"):
        self.calls += 1
        return [[float(len(text)), 1.0] for text in texts]


class _BrokenEmbedder(_Embedder):
    """An embedding model that cannot load: what a failed download or a missing extra looks like."""

    def embed(self, texts, input_type="document"):
        raise OSError("could not download BAAI/bge-base-en-v1.5")


def _documents_settings(model: str) -> dict:
    return {"documents": {"embedding_model": model, "rerank": False}}


def test_one_embedding_client_is_shared_by_every_store(tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr(
        "kokua.registry.context.embedding_client_for", lambda model, **_: made.append(model) or _Embedder()
    )
    config = _collections_config(tmp_path, toolset_settings=_documents_settings("hf:example/model"))
    state = _state(config)

    _granted(state, "documents")
    _granted(state, "work")

    assert made == ["hf:example/model"]
    state.close()


def test_building_the_toolset_embeds_nothing(tmp_path, monkeypatch):
    embedder = _Embedder()
    monkeypatch.setattr("kokua.registry.context.embedding_client_for", lambda model, **_: embedder)
    state = _state(_collections_config(tmp_path, toolset_settings=_documents_settings("hf:example/model")))

    _granted(state, "documents")

    assert embedder.calls == 0
    state.close()


def test_an_empty_embedding_model_is_keyword_only(real_embedding_factory, monkeypatch):
    from kokua.registry.context import embedding_client_for

    made = []
    monkeypatch.setattr("kokua.registry.context.EmbeddingClient", lambda model: made.append(model) or _Embedder())

    assert embedding_client_for("") is None
    assert made == []


def test_an_embedding_client_is_built_on_first_use_and_only_once(real_embedding_factory, monkeypatch):
    """Building AIMU's client for an `hf:` model imports torch, seconds that would otherwise land on the event
    loop whenever `documents` is resident. So nothing is built until the index first asks the client for
    something, which happens inside a search, on a tool worker thread."""
    from kokua.registry.context import embedding_client_for

    made = []
    monkeypatch.setattr("kokua.registry.context.EmbeddingClient", lambda model: made.append(model) or _Embedder())

    client = embedding_client_for("hf:example/model")
    assert made == []

    assert client.spec.id == "fake:embedder"
    client.embed(["a"], input_type="document")
    client.embed(["b"], input_type="query")
    assert made == ["hf:example/model"]


def test_an_embedding_model_without_a_provider_fails_at_build(real_embedding_factory):
    from kokua.registry.context import embedding_client_for

    with pytest.raises(ToolsetError, match=r'\[documents\].embedding_model.*nonsense.*""'):
        embedding_client_for("nonsense")


def test_an_unbuildable_embedding_model_fails_on_first_use_and_alerts_once(real_embedding_factory):
    from kokua.registry.context import embedding_client_for

    alerts = []
    client = embedding_client_for("nonsense:model", on_failure=alerts.append)

    for _ in range(2):
        with pytest.raises(ToolsetError, match=r'\[documents\].embedding_model.*nonsense:model.*""'):
            client.spec
    assert len(alerts) == 1
    assert "nonsense:model" in alerts[0]


def test_a_failed_embedding_load_leaves_keyword_search_working_and_alerts(
    tmp_path, real_embedding_factory, monkeypatch
):
    """A missing `[hf]` extra is an ImportError from AIMU's factory. `PassageIndex` re-raises an ImportError
    from opening its vectors but runs keyword-only on anything else, so the client has to hand it the
    latter, or every search fails outright instead of degrading."""

    def missing_extra(model):
        raise ImportError("HuggingFace embedding support requires the [hf] extra")

    monkeypatch.setattr("kokua.registry.context.EmbeddingClient", missing_extra)
    state = _state(_collections_config(tmp_path, toolset_settings=_documents_settings("hf:example/model")))
    alerts = []
    state.alert_soon = alerts.append
    search = _granted(state, "work")["search_documents"]

    found = search("transformer")
    search("transformer")

    assert "[work] /roadmap.md" in found
    assert "semantic search is unavailable" in found
    assert "[hf] extra" in found
    # AIMU 0.42.1 reports it as the model's problem; before, the note named the vector index and suggested
    # deleting it, which would have thrown embeddings away for nothing.
    assert "embedding model could not be loaded" in found
    assert "delet" not in found
    assert len(alerts) == 1
    state.close()


def test_a_failing_embedding_model_leaves_keyword_search_working_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr("kokua.registry.context.embedding_client_for", lambda model, **_: _BrokenEmbedder())
    state = _state(_collections_config(tmp_path, toolset_settings=_documents_settings("hf:example/model")))
    search = _granted(state, "work")["search_documents"]

    # The first search starts the index's background embedding, which is where the model fails to load.
    deadline = time.monotonic() + 5
    found = search("transformer")
    while "semantic search is unavailable" not in found and time.monotonic() < deadline:
        time.sleep(0.02)
        found = search("transformer")

    assert "[work] /roadmap.md" in found
    assert "semantic search is unavailable" in found
    assert "could not download" in found
    assert "keyword matches only" in found
    state.close()


def test_compose_subagent_with_a_collection_is_scoped_and_read_only(tmp_path):
    """A composed worker draws from the whole registry, so a part name is how the entry agent hands it one
    vault to read rather than every collection with write access."""
    from kokua.toolsets.capabilities import _compose_spec
    from tests.helpers import allow_all_gates

    config = _collections_config(tmp_path, agents={"assistant": AgentConfig(available=["capabilities"])})
    state = _state(config)
    state.gate_for = allow_all_gates
    spec = _compose_spec("reader", ["work"], "Summarize the roadmap.", state, extra_tools=None, model="ollama:test")
    tools = {fn.__name__: fn for fn in spec["tools"]}

    assert tools.keys() == {"list_documents", "read_document", "search_documents"}
    assert "[work] /roadmap.md" in tools["search_documents"]("transformer")
    state.close()


# --- add_document_collection ----------------------------------------------------------------------


def _addable(tmp_path, **settings):
    """A whole-documents state whose config file lives in ``tmp_path``, and the folder to add."""
    folder = tmp_path / "papers"
    folder.mkdir()
    config = AssistantConfig(
        data_dir=tmp_path / "data", config_path=tmp_path / "config.toml", toolset_settings={"documents": settings}
    )
    return _state(config), folder


def test_whole_grant_has_add_collection(tmp_path):
    state, _ = _addable(tmp_path)

    assert "add_document_collection" in _granted(state, "documents")
    state.close()


def test_part_grant_lacks_add_collection(tmp_path):
    state = _state(_collections_config(tmp_path))

    assert "add_document_collection" not in _granted(state, "work")
    assert "add_document_collection" not in _granted(state, "personal_write", "work")
    state.close()


def _live(state: LiveState) -> LiveState:
    """``state`` with the composition root's live-add hook, which a bare ``LiveState`` lacks."""
    from kokua.core.build import add_collection

    state.add_collection = lambda entry: add_collection(state, entry)
    return state


async def test_add_collection_tool_makes_the_collection_searchable_now(tmp_path):
    state, folder = _addable(tmp_path)
    _live(state)
    (folder / "zebra.md").write_text("A zebra is striped.\n")
    tools = _granted(state, "documents")

    result = await tools["add_document_collection"]("papers", str(folder), "My papers.")

    assert "searchable now" in result and "/reload" not in result
    assert "440 MB" in result and "read-only" in result
    assert 'name = "papers"' in (tmp_path / "config.toml").read_text()
    assert "[papers] /zebra.md" in tools["search_documents"]("zebra")
    assert "- papers (read-only): My papers." in tools["list_documents"]()
    assert "papers" in state.registry.parts
    state.close()


async def test_add_collection_tool_gives_no_download_note_for_keyword_only_search(tmp_path):
    state, folder = _addable(tmp_path, embedding_model="")
    _live(state)
    result = await _granted(state, "documents")["add_document_collection"]("papers", str(folder), "My papers.")

    assert "searchable now" in result and "download" not in result
    state.close()


async def test_add_collection_tool_without_a_live_hook_says_reload(tmp_path):
    state, folder = _addable(tmp_path)

    result = await _granted(state, "documents")["add_document_collection"]("papers", str(folder), "My papers.")

    assert "not searchable yet" in result and "/reload" in result
    assert 'name = "papers"' in (tmp_path / "config.toml").read_text()
    assert [collection.name for collection in state.config.document_collections] == []
    state.close()


async def test_add_collection_tool_falls_back_to_reload_when_running_state_disagrees(tmp_path):
    """A writable collection hand-removed from config.toml is still live until a reload, and a read-only
    folder inside it would be writable through it: the file accepts the add, the running state must not."""
    vault = tmp_path / "vault"
    inner = vault / "inner"
    inner.mkdir(parents=True)
    config = AssistantConfig(
        data_dir=tmp_path / "data",
        config_path=tmp_path / "config.toml",
        document_collections=[DocumentCollectionConfig("vault", vault, writable=True)],
    )
    state = _live(_state(config))
    changed: list = []
    state.collections_changed = lambda: changed.append(True)

    result = await _granted(state, "documents")["add_document_collection"]("inner", str(inner), "d")

    assert "not searchable yet" in result and "/reload" in result and "writable" in result
    assert 'name = "inner"' in (tmp_path / "config.toml").read_text()
    assert "inner" not in state.document_stores()
    assert [collection.name for collection in state.config.document_collections] == ["vault"]
    assert "inner" not in state.registry.parts and not changed
    state.close()


async def test_a_refused_config_write_changes_nothing_live(tmp_path):
    state, folder = _addable(tmp_path)
    _live(state)
    changed: list = []
    state.collections_changed = lambda: changed.append(True)

    result = await _granted(state, "documents")["add_document_collection"]("Bad Name", str(folder), "d")

    assert "not a usable collection name" in result
    assert list(state.document_stores()) == ["kokua"] and not state.config.document_collections and not changed
    state.close()


async def test_a_live_add_announces_the_collection_list_changed(tmp_path):
    state, folder = _addable(tmp_path)
    _live(state)
    changed: list = []
    state.collections_changed = lambda: changed.append(True)

    await _granted(state, "documents")["add_document_collection"]("papers", str(folder), "My papers.")

    assert changed == [True]
    state.close()


@pytest.mark.parametrize("name", ["kokua", "documents", "core", "all", "kokua_write"])
async def test_add_collection_tool_refuses_names_that_would_fail_startup(tmp_path, name):
    state, folder = _addable(tmp_path)
    result = await _granted(state, "documents")["add_document_collection"](name, str(folder), "d")

    assert "name" in result.lower()
    assert not (tmp_path / "config.toml").exists()
    state.close()


async def test_add_collection_tool_renders_a_refused_folder_as_a_sentence(tmp_path):
    state, _ = _addable(tmp_path)
    result = await _granted(state, "documents")["add_document_collection"]("papers", str(tmp_path / "nope"), "d")

    assert result.startswith("Not added:") and "does not exist" in result
    state.close()


async def test_add_collection_tool_answers_a_nul_byte_and_a_broken_config_with_a_sentence(tmp_path):
    state, folder = _addable(tmp_path)
    tool = _granted(state, "documents")["add_document_collection"]

    nul = await tool("papers", str(folder) + "\0x", "d")
    (tmp_path / "config.toml").write_text("[[documents.collection\n", encoding="utf-8")
    broken = await tool("papers", str(folder), "d")

    assert nul.startswith("Not added:") and "resolve" in nul
    assert broken.startswith("Not added:")
    state.close()


async def test_add_collection_tool_answers_an_os_error_with_a_sentence(tmp_path, monkeypatch):
    state, folder = _addable(tmp_path)
    tool = _granted(state, "documents")["add_document_collection"]

    def fail(*args, **kwargs):
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr("kokua.config.store.write_atomically", fail)

    result = await tool("papers", str(folder), "d")
    assert "read-only filesystem" in result and "config.toml could not be written" in result
    state.close()


async def test_add_collection_tool_refuses_a_name_whose_write_twin_is_a_toolset(tmp_path):
    from kokua.registry import Toolset

    twin = Toolset(name="shelf_write", description="d", build=lambda ctx: [])
    folder = tmp_path / "papers"
    folder.mkdir()
    config = AssistantConfig(data_dir=tmp_path / "data", config_path=tmp_path / "config.toml")
    state = LiveState(config=config, registry=with_parts(register([("kokua", [DOCUMENTS, twin])]), config))
    result = await _granted(state, "documents")["add_document_collection"]("shelf", str(folder), "d")

    assert "already in use" in result
    assert not (tmp_path / "config.toml").exists()
    state.close()


async def test_add_collection_tool_refuses_the_name_of_a_server_added_this_session(tmp_path):
    state, folder = _addable(tmp_path)
    (tmp_path / "config.toml").write_text('[[mcp.server]]\nurl = "https://x/mcp"\nname = "broker"\n', encoding="utf-8")
    before = (tmp_path / "config.toml").read_bytes()

    result = await _granted(state, "documents")["add_document_collection"]("broker", str(folder), "d")

    assert "already in use" in result
    assert (tmp_path / "config.toml").read_bytes() == before
    state.close()


async def test_two_adds_at_once_keep_the_file_and_the_running_state_in_step(tmp_path):
    """The model may call the add once per folder in parallel. The file write is load, change, write, so two
    overlapping writes keep only the last one's entry, which would leave a collection searchable now and gone
    at the next reload. Adds therefore run whole, one at a time."""
    import asyncio
    import tomllib

    for trial in range(10):
        base = tmp_path / f"t{trial}"
        alpha, beta = base / "alpha", base / "beta"
        alpha.mkdir(parents=True)
        beta.mkdir(parents=True)
        state = _live(_state(AssistantConfig(data_dir=base / "data", config_path=base / "config.toml")))
        tool = _granted(state, "documents")["add_document_collection"]

        results = await asyncio.gather(tool("alpha", str(alpha), "A"), tool("beta", str(beta), "B"))

        on_file = {
            entry["name"] for entry in tomllib.loads((base / "config.toml").read_text())["documents"]["collection"]
        }
        assert on_file == {collection.name for collection in state.config.document_collections} == {"alpha", "beta"}
        assert all("searchable now" in result for result in results)
        state.close()


async def test_two_adds_of_one_folder_at_once_open_one_store(tmp_path):
    import asyncio

    state, folder = _addable(tmp_path)
    _live(state)
    tool = _granted(state, "documents")["add_document_collection"]

    results = await asyncio.gather(tool("one", str(folder), "d"), tool("two", str(folder), "d"))

    assert sum("searchable now" in result for result in results) == 1
    assert len(state.config.document_collections) == 1
    state.close()


async def test_an_unexpected_failure_applying_live_still_says_it_is_on_file(tmp_path):
    state, folder = _addable(tmp_path)

    async def broken(entry):
        raise RuntimeError("something nobody expected")

    state.add_collection = broken

    result = await _granted(state, "documents")["add_document_collection"]("papers", str(folder), "d")

    assert "not searchable yet" in result and "/reload" in result
    assert 'name = "papers"' in (tmp_path / "config.toml").read_text()
    state.close()
