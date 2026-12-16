"""Shared test fixtures."""

from __future__ import annotations

import pytest

#: What an unset ``[assistant].model`` resolves to under test. See ``pin_default_model``.
TEST_DEFAULT_MODEL = "lmstudio:kokua-test-default@http://test-host:1234"


@pytest.fixture(autouse=True)
def pin_default_model(monkeypatch):
    """Pin the model a config with no ``[assistant].model`` resolves to.

    ``AssistantConfig.default_model`` asks AIMU for its default, and AIMU's answer is
    ``AIMU_LANGUAGE_MODEL`` if that is exported and a probe of the local servers if it is not. Both
    reach outside the sandbox: the env-var read loads a ``.env`` found by walking up from the working
    directory (a developer's ``~/devel/.env`` is two levels above this checkout, and did leak into a
    run here), and the probe makes an HTTP call. Neither belongs in a mock-only suite, and either one
    makes an assertion about the default depend on the machine it runs on.

    Pinned rather than stubbed out, so the real resolver still runs and the extended grammar is what
    the suite exercises. The value is deliberately an endpoint-carrying ad-hoc string: that is the
    shape that was silently losing its endpoint, so it is the shape the default should have here.
    A test wanting a different answer sets ``config.model`` or patches the resolver itself.
    """
    monkeypatch.setenv("AIMU_LANGUAGE_MODEL", TEST_DEFAULT_MODEL)


@pytest.fixture(autouse=True)
def isolate_state(monkeypatch, tmp_path):
    """Point state at a throwaway dir holding a real config, so tests never touch the developer's.

    Tests resolve the default config (``$KOKUA_HOME/config.toml``) and open stores under
    ``$KOKUA_HOME/data``; isolating the root keeps them off a developer's real state.

    The config file is seeded with the shipped example rather than left absent, because config.toml is
    required: Kokua will not start without one, so "no config file" is not a state worth simulating by
    default. The few tests that exercise the missing-file error write to a path of their own.
    """
    home = tmp_path / "kokua-home"
    monkeypatch.setenv("KOKUA_HOME", str(home))
    monkeypatch.delenv("KOKUA_CONFIG", raising=False)

    from kokua.config import file as settings

    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(settings.example_text(), encoding="utf-8")


@pytest.fixture(autouse=True)
def keyword_only_documents(request, monkeypatch):
    """Search document collections by keyword alone, as ``[documents].embedding_model = ""`` would.

    The shipped embedding model is a Hugging Face download of several hundred megabytes, fetched on the
    first embed, and any test that searches a collection would otherwise reach for it. Stubbed at
    ``kokua.registry.context.embedding_client_for``, the one place Kokua turns the setting into a client.

    To opt in, take one of two routes. A test wanting embeddings without a model patches
    ``embedding_client_for`` itself with a fake client (its patch lands after this one, so it wins). A
    test of the factory itself requests the ``real_embedding_factory`` fixture, which leaves it
    unpatched, and then patches ``kokua.registry.context.EmbeddingClient`` so nothing downloads there either.
    """
    if "real_embedding_factory" in request.fixturenames:
        return
    monkeypatch.setattr("kokua.registry.context.embedding_client_for", lambda model, **_: None)


@pytest.fixture
def real_embedding_factory():
    """Opts a test out of ``keyword_only_documents``. It does nothing else: see that fixture."""


@pytest.fixture(autouse=True)
def no_generated_titles(monkeypatch):
    """Stub out the generated conversation title, since writing one is a model call.

    The suite is mock-only, and this is the one model call no test asks for: it is spawned in the
    background by any first turn (see ``core/titles.py``). Stubbed to "the endpoint had nothing to
    say", which is the documented fallback path, so a test that does not care keeps the truncated
    placeholder ``derive_title`` already gave it. A test about generated titles patches this again
    with the answer it wants.

    Both title calls are stubbed. The whole-conversation one is spawned by a rename rather than by a
    turn, so it is reachable only from a test that asked for it, but stubbing one and not the other
    would leave a real endpoint one ``retitle`` control away.
    """

    async def no_title(model, first_message, **kwargs):
        return None

    monkeypatch.setattr("kokua.core.titles.summarize_title", no_title)
    monkeypatch.setattr("kokua.core.titles.summarize_conversation_title", no_title)


@pytest.fixture(autouse=True)
def reset_current_address():
    """Undo the one side effect `MessageBus.reader`/`entry_reader` have beyond the bus itself:
    setting `core/messaging.py`'s `current_address`. Unlike `current_bus` and the other turn-scoped
    contextvars, which only the code that explicitly manages a turn ever touches, this one is set by
    a method several tests here call for reasons that have nothing to do with addressing (roster
    mechanics in `tests/core/test_messaging.py`, a real turn run in `tests/core/test_delegation.py`,
    `tests/core/test_turns.py`, and `tests/workflows/planning/test_runner.py`), so without a reset
    whichever test last opened a reader leaves its address as the ambient value for whatever runs
    next in this process -- nothing in those tests' own code resets it, since they do not know it
    exists.
    """
    from kokua.core.messaging import current_address

    token = current_address.set(None)
    yield
    current_address.reset(token)


@pytest.fixture(autouse=True)
def stop_chroma_systems():
    """Stop every Chroma system a test started, so its OS threads end with the test.

    Chroma keeps one system per path in a process-wide cache, and stops one only when the last client
    on it is closed. A system runs about seventeen native threads, and every test building an assistant
    opens one under its own ``KOKUA_HOME`` (the memory store), while most such tests never close the
    assistant, so ``LiveState.close()`` never reaches ``SemanticMemoryStore.close()`` (AIMU 0.42.0) for
    them. So each system lived until the process ended, and the suite accumulated them until macOS's
    per-process thread limit
    (``kern.num_taskthreads``, 9216) was reached, at which point the next system hung in native code
    starting its runtime rather than raising.

    Only systems opened during the test are stopped, by the cache's private names, because the public
    ``clear_system_cache`` forgets a system without stopping it, which leaves its threads running.
    """
    from chromadb.api.shared_system_client import SharedSystemClient

    before = set(SharedSystemClient._identifier_to_system)
    yield
    for identifier in set(SharedSystemClient._identifier_to_system) - before:
        SharedSystemClient._identifier_to_refcount.pop(identifier, None)
        SharedSystemClient._identifier_to_system.pop(identifier).stop()


@pytest.fixture(autouse=True)
def no_first_run(monkeypatch, request):
    """Keep the first-run skill install and welcome conversation from changing any other test.

    ``Assistant.create`` copies the setup skills in when no sessions file exists yet, which is the state of
    almost every test's fresh tmp dir, and the welcome would be that tmp dir's only conversation, with a title and
    a note most tests never expect. A test about either requests the ``first_run`` fixture.
    """
    if "first_run" in request.fixturenames:
        return
    monkeypatch.setattr("kokua.core.welcome.install_setup_skills", lambda config: [])
    monkeypatch.setattr("kokua.core.welcome.build_welcome", lambda config, registry: None)


@pytest.fixture
def first_run():
    """Opts a test out of ``no_first_run``. It does nothing else: see that fixture."""
