"""LiveState's laziness is the mechanism that replaced the `memory = true` config flag, so it is worth
pinning directly: shared across agents when declared, never constructed when not."""

import threading

import pytest

from kokua.config.schema import BUILTIN_COLLECTION, AssistantConfig, DocumentCollectionConfig
from kokua.registry.context import LiveState, ToolsetContext
from kokua.mcp.auth import OAuthSettings


def _state(tmp_path) -> LiveState:
    return LiveState(
        config=AssistantConfig(data_dir=tmp_path),
        notify=None,
        oauth=OAuthSettings(storage_dir=tmp_path / "mcp-oauth"),
        connections=[],
        for_each_agent=lambda apply: None,
        reapply_config=None,
    )


def test_memory_store_is_one_object_across_two_agent_contexts(tmp_path):
    state = _state(tmp_path)
    first = ToolsetContext(state=state, agent=object(), agent_name="assistant")
    second = ToolsetContext(state=state, agent=object(), agent_name="assistant")
    assert first.state.memory_store is second.state.memory_store


def test_a_built_memory_store_is_read_while_the_document_stores_are_being_built(tmp_path):
    """Agents are wired on the event loop, so a collection on a hung network drive must not hold them up."""
    state = _state(tmp_path)
    built = state.memory_store
    read = []
    with state._documents_lock:
        reader = threading.Thread(target=lambda: read.append(state.memory_store), daemon=True)
        reader.start()
        reader.join(2)
        assert read == [built]


def test_memory_store_is_not_constructed_until_asked_for(tmp_path):
    state = _state(tmp_path)
    assert state.built_memory_store is None
    assert not (tmp_path / "topics").exists()


def test_context_passes_config_through(tmp_path):
    state = _state(tmp_path)
    ctx = ToolsetContext(state=state, agent=object(), agent_name="assistant")
    assert ctx.config is state.config


def test_skill_manager_is_cached(tmp_path):
    state = _state(tmp_path)
    assert state.skill_manager is state.skill_manager


# ---------------------------------------------------------------------------
# The host context skill scripts run with. A script cannot discover where Kokua serves downloads from
# or which address it may mail, and every route to a script has to pass the same map, since a route
# that forgets raises nothing: the script just runs with the settings missing and says it is
# unconfigured.
# ---------------------------------------------------------------------------


def test_script_env_carries_the_configured_email_settings(tmp_path):
    state = LiveState(
        config=AssistantConfig(
            data_dir=tmp_path,
            email_host="smtp.example.com",
            email_port=465,
            email_to="user@example.com",
            email_from="sender@example.com",
            email_username="login@example.com",
            email_use_ssl=True,
        )
    )
    env = state.script_env()
    assert env["KOKUA_EMAIL_HOST"] == "smtp.example.com"
    assert env["KOKUA_EMAIL_PORT"] == "465"
    assert env["KOKUA_EMAIL_TO"] == "user@example.com"
    assert env["KOKUA_EMAIL_FROM"] == "sender@example.com"
    assert env["KOKUA_EMAIL_USERNAME"] == "login@example.com"
    assert env["KOKUA_EMAIL_USE_SSL"] == "1"
    assert env["KOKUA_DOWNLOADS_DIR"] == str(state.config.downloads_path)
    assert env["KOKUA_IMAGES_DIR"] == str(state.config.images_path)


def test_script_env_omits_the_password(tmp_path):
    """It is already in this process's environment, which the subprocess inherits, so copying it here
    would duplicate a secret for no gain."""
    state = _state(tmp_path)
    assert not any("PASSWORD" in key for key in state.script_env())


def test_script_env_omits_unset_email_settings(tmp_path):
    """An empty host is not the same as a host set to "", which the script would try to connect to."""
    env = _state(tmp_path).script_env()
    assert "KOKUA_EMAIL_HOST" not in env
    assert "KOKUA_EMAIL_TO" not in env


def test_context_names_the_agent_it_is_building_for(tmp_path):
    """The name, unlike the live ``agent`` object, is known at every construction site. It is what lets a
    toolset ask the config what its own holder runs on: a live client does not retain the model string it
    was built from, so the object could not answer even where it is present."""
    ctx = ToolsetContext(state=_state(tmp_path), agent=None, agent_name="researcher")
    assert ctx.agent_name == "researcher"


class _SlowStore:
    """A document store whose close joins a busy index worker, as AIMU's does for up to ten seconds."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.closed = False

    def close(self) -> None:
        import time

        time.sleep(self.seconds)
        self.closed = True


async def test_aclose_closes_document_stores_without_blocking_the_event_loop(tmp_path):
    """In the web front end a LiveState lives per connection, so a reload during a first index build
    closes stores on the server's one loop. Closing them there would stall every other connection."""
    import asyncio
    import time

    state = _state(tmp_path)
    stores = [_SlowStore(0.4), _SlowStore(0.4)]
    state._document_stores = {"a": stores[0], "b": stores[1]}

    started = time.monotonic()
    closing = asyncio.create_task(state.aclose())
    await asyncio.sleep(0.05)
    assert time.monotonic() - started < 0.2, "the loop stalled while the stores closed"
    assert not closing.done()
    await closing
    assert all(store.closed for store in stores)
    assert time.monotonic() - started < 0.75, "the stores closed one after another rather than together"


def test_close_closes_every_document_store_together(tmp_path):
    import time

    state = _state(tmp_path)
    stores = [_SlowStore(0.3), _SlowStore(0.3), _SlowStore(0.3)]
    state._document_stores = dict(zip("abc", stores))

    started = time.monotonic()
    state.close()
    assert all(store.closed for store in stores)
    assert time.monotonic() - started < 0.6


def test_close_stops_a_built_memory_store_and_a_later_read_opens_a_fresh_one(tmp_path):
    """The store's index runs a worker thread, and the web front end builds a state per connection."""
    state = _state(tmp_path)
    first = state.memory_store
    first.write("/drinks.md", "# drinks\n\n## 2026-01-02\nThe user prefers tea.\n")
    assert first.search_passages("tea", 1)

    state.close()
    state.close()

    assert state.built_memory_store is None
    assert state.memory_store is not first
    assert state.memory_store.search_passages("tea", 1)[0].path == "/drinks.md"


def test_close_does_not_build_a_memory_store_nobody_used(tmp_path):
    state = _state(tmp_path)
    state.close()
    assert state.built_memory_store is None


async def test_aclose_releases_the_memory_store_too(tmp_path):
    state = _state(tmp_path)
    assert state.memory_store is not None
    await state.aclose()
    assert state.built_memory_store is None


def test_memory_store_is_a_topic_folder_with_its_index_outside_it(tmp_path):
    state = _state(tmp_path)
    state.memory_store.write("/travel.md", "# travel\n\n## 2026-01-02\nLikes trains.\n")
    assert (tmp_path / "topics" / "travel.md").is_file()
    assert state.memory_store.search_passages("trains", 1)[0].path == "/travel.md"
    assert (tmp_path / "index" / "memory").is_dir()
    assert [path.name for path in (tmp_path / "topics").iterdir()] == ["travel.md"]
    state.close()


@pytest.mark.parametrize("memory_first", [True, False])
def test_memory_and_documents_share_one_embedding_client(tmp_path, monkeypatch, memory_first):
    built = []
    client = object()
    monkeypatch.setattr("kokua.registry.context.embedding_client_for", lambda model, **_: built.append(model) or client)
    state = _state(tmp_path)
    reads = [lambda: state.memory_store, state.document_stores]
    for read in reads if memory_first else reversed(reads):
        read()
    assert len(built) == 1
    assert state.memory_store._embedding_client is state.document_store._embedding_client is client


def test_tasks_reads_lifecycle_pending_when_a_run_is_asked_for(tmp_path):
    """`tasks` can be built before the composition root assigns `lifecycle_pending`; a value captured then
    would leave run-now unrefused while a reload or restart is pending, for the life of the process."""
    state = _state(tmp_path)
    tasks = state.tasks
    assert tasks.run_refused() is False

    pending = [True]
    state.lifecycle_pending = lambda: bool(pending)
    assert tasks.run_refused() is True
    pending.clear()
    assert tasks.run_refused() is False


def _collection_state(tmp_path, monkeypatch) -> tuple[LiveState, list]:
    """A state with keyword-only collections, counting how many embedding clients it builds."""
    built: list = []

    def counting(model, *, on_failure=None):
        built.append(model)
        return None

    monkeypatch.setattr("kokua.registry.context.embedding_client_for", counting)
    state = _state(tmp_path)
    state.config.data_dir = tmp_path / "data"
    return state, built


def _papers(tmp_path):
    folder = tmp_path / "papers"
    folder.mkdir()
    return DocumentCollectionConfig("papers", folder, description="Papers.")


def test_an_added_collection_joins_built_stores_with_the_shared_client(tmp_path, monkeypatch):
    state, built = _collection_state(tmp_path, monkeypatch)
    state.document_stores()

    state.add_document_collection(_papers(tmp_path))

    assert list(state.document_stores()) == [BUILTIN_COLLECTION, "papers"]
    assert len(built) == 1
    assert [collection.name for collection in state.config.document_collections] == ["papers"]
    state.close()


def test_an_added_collection_is_built_once_when_the_stores_were_not_built_yet(tmp_path, monkeypatch):
    state, _ = _collection_state(tmp_path, monkeypatch)

    state.add_document_collection(_papers(tmp_path))

    assert state.built_document_stores is None
    assert list(state.document_stores()) == [BUILTIN_COLLECTION, "papers"]
    assert [collection.name for collection in state.config.document_collections] == ["papers"]
    state.close()


@pytest.mark.parametrize("built_first", [True, False])
def test_adding_a_held_name_raises_and_changes_nothing(tmp_path, monkeypatch, built_first):
    state, _ = _collection_state(tmp_path, monkeypatch)
    if built_first:
        state.document_stores()
    state.add_document_collection(_papers(tmp_path))
    other = tmp_path / "other"
    other.mkdir()

    for name in ("papers", BUILTIN_COLLECTION):
        with pytest.raises(ValueError, match=name):
            state.add_document_collection(DocumentCollectionConfig(name, other))

    assert list(state.document_stores()) == [BUILTIN_COLLECTION, "papers"]
    assert len(state.config.document_collections) == 1
    state.close()
