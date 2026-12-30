"""The startup preflight that turns a too-old AIMU into an instruction instead of an ImportError."""

from __future__ import annotations

import asyncio
import dataclasses
from importlib.metadata import PackageNotFoundError
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest

from kokua import aimu_compat
from kokua.aimu_compat import AimuVersionError, MINIMUM_AIMU, _release, require_aimu
from tests.helpers import minimal_pdf

#: A version string that clears the floor, whatever the floor currently is. Derived rather than
#: written out, because these tests exercise the probe rather than the floor: a literal here goes
#: stale on the next bump and fails every one of them for a reason that has nothing to do with what
#: they check. The floor itself is pinned with explicit old versions in the two tests above.
AT_FLOOR = ".".join(str(n) for n in MINIMUM_AIMU)


def test_release_reads_the_numeric_prefix():
    assert _release("0.13.1") == (0, 13, 1)
    assert _release("0.14.0.dev1") == (0, 14, 0)  # a pre-release of a new enough version still passes
    assert _release("1.0") == (1, 0)


def test_the_installed_aimu_satisfies_the_floor():
    """The suite runs against the AIMU Kokua declares, so the preflight must pass here."""
    require_aimu()


def test_an_old_version_names_both_fixes(monkeypatch):
    monkeypatch.setattr(aimu_compat, "_PROBE_UNRELEASED", None)
    monkeypatch.setattr(aimu_compat, "version", lambda name: "0.12.0")
    with pytest.raises(AimuVersionError) as excinfo:
        require_aimu()
    message = str(excinfo.value)
    assert "0.12.0" in message and ".".join(str(n) for n in MINIMUM_AIMU) in message
    assert "../aimu" in message  # update the sibling checkout
    assert "--no-sources" in message  # or stop using it


def test_a_missing_aimu_is_reported_as_such(monkeypatch):
    def absent(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(aimu_compat, "version", absent)
    with pytest.raises(AimuVersionError, match="not installed"):
        require_aimu()


def test_a_version_one_release_below_the_floor_is_caught(monkeypatch):
    """The floor moves with the capabilities Kokua uses, so the previous release must fail."""
    monkeypatch.setattr(aimu_compat, "version", lambda name: "0.31.0")
    with pytest.raises(AimuVersionError, match="0.31.0"):
        require_aimu()


def test_a_probe_that_checks_a_set_member_still_works(monkeypatch):
    """The probe follows whatever shape its surface has, and a set member is one of the three.

    Membership was the shape for 0.18.0's ``generate_kwargs``, 0.28.0's ``CONTINUING``, and 0.31.0's
    ``"compaction"``, twice on that same set, which is the point the set keeps making: its presence says
    nothing, and only its contents date a checkout. Exercised here against a stand-in rather than the
    live surface, which is a name lookup today, so the branch stays covered whatever the probe grips next.
    """
    monkeypatch.setattr(aimu_compat, "version", lambda name: AT_FLOOR)
    monkeypatch.setattr(aimu_compat, "_PROBE_CLASS", None)
    monkeypatch.setattr(aimu_compat, "_PROBE_SYMBOL", "SUBAGENT_SPEC_KEYS")
    monkeypatch.setattr(aimu_compat, "_PROBE_MEMBER", "generate_kwargs")
    monkeypatch.setattr(
        aimu_compat.importlib,
        "import_module",
        lambda name: SimpleNamespace(
            __file__="/somewhere/aimu/tools/builtin.py",
            SUBAGENT_SPEC_KEYS=frozenset({"system_message", "tools", "model", "thinking"}),
        ),
    )
    with pytest.raises(AimuVersionError, match="generate_kwargs"):
        require_aimu()


def test_a_probe_that_checks_an_enum_member_still_works(monkeypatch):
    """Two container shapes reach the same check. A frozenset answers ``in`` by value, and so does an
    enum class, whose capability is a member's name, so the check reads ``__members__`` when it is
    there and the container itself when it is not.
    """
    from enum import Enum

    class _OldPhases(str, Enum):
        THINKING = "thinking"

    monkeypatch.setattr(aimu_compat, "version", lambda name: AT_FLOOR)
    monkeypatch.setattr(aimu_compat, "_PROBE_CLASS", None)
    monkeypatch.setattr(aimu_compat, "_PROBE_SYMBOL", "StreamingContentType")
    monkeypatch.setattr(aimu_compat, "_PROBE_MEMBER", "CONTINUING")
    monkeypatch.setattr(
        aimu_compat.importlib,
        "import_module",
        lambda name: SimpleNamespace(
            __file__="/somewhere/aimu/models/_base/shared.py",
            StreamingContentType=_OldPhases,
        ),
    )
    with pytest.raises(AimuVersionError, match="CONTINUING"):
        require_aimu()


def test_a_new_enough_version_string_over_older_code_is_still_caught(monkeypatch):
    """An editable checkout's version says what its branch claims, not what its code contains, so a
    sibling on an older branch can report the floor while missing the surface behind it."""
    monkeypatch.setattr(aimu_compat, "version", lambda name: AT_FLOOR)
    monkeypatch.setattr(aimu_compat, "_PROBE_CLASS", None)
    monkeypatch.setattr(
        aimu_compat.importlib,
        "import_module",
        lambda name: SimpleNamespace(__file__="/somewhere/aimu/aio/__init__.py"),
    )
    with pytest.raises(AimuVersionError, match=aimu_compat._PROBE_SYMBOL):
        require_aimu()


def test_the_probe_catches_a_sibling_whose_base_class_alone_was_updated(monkeypatch):
    """The two-hop class lookup (``_PROBE_CLASS``) and the signature check compose for the first time
    here, and the combination is the whole reason the probe grips the subclass rather than the base
    class.

    Fabricates the exact adversarial checkout that existed mid-release: ``aio.Agent.run`` already
    carries ``steering``, from the *first* of the release's steering commits, while ``aio.SkillAgent.run``
    does not yet, because it cannot delegate to ``super().run()`` and repeats the base method's whole
    parameter list by hand instead. An ``Agent``-shaped probe would wave that sibling through; the real
    probe, pointed at ``SkillAgent``, has to refuse it, and then pass once the stand-in ``SkillAgent``
    catches up, matching ``test_a_probe_that_checks_a_keyword_argument_still_works``'s convention of
    exercising the negative against a stand-in rather than the live surface.
    """

    class _StandInAgent:
        def run(self, task, steering=None):
            pass

    class _StandInSkillAgentWithoutSteering:
        def run(self, task):
            pass

    monkeypatch.setattr(aimu_compat, "version", lambda name: AT_FLOOR)
    monkeypatch.setattr(aimu_compat, "_PROBE_MODULE", "aimu.aio")
    monkeypatch.setattr(aimu_compat, "_PROBE_CLASS", "SkillAgent")
    monkeypatch.setattr(aimu_compat, "_PROBE_SYMBOL", "run")
    monkeypatch.setattr(aimu_compat, "_PROBE_PARAMETER", "steering")
    monkeypatch.setattr(aimu_compat, "_PROBE_MEMBER", None)
    monkeypatch.setattr(
        aimu_compat.importlib,
        "import_module",
        lambda name: SimpleNamespace(
            __file__="/somewhere/aimu/aio/__init__.py",
            Agent=_StandInAgent,
            SkillAgent=_StandInSkillAgentWithoutSteering,
        ),
    )
    with pytest.raises(AimuVersionError, match="steering"):
        require_aimu()

    class _StandInSkillAgentWithSteering:
        def run(self, task, steering=None):
            pass

    monkeypatch.setattr(
        aimu_compat.importlib,
        "import_module",
        lambda name: SimpleNamespace(
            __file__="/somewhere/aimu/aio/__init__.py",
            Agent=_StandInAgent,
            SkillAgent=_StandInSkillAgentWithSteering,
        ),
    )
    require_aimu()


def test_the_probe_targets_the_document_trash():
    """The surface today is ``aimu.memory.DocumentStore.trash``, which AIMU's ``delete_document`` tool calls,
    first released in 0.51.0.

    ``toolsets/documents.py`` takes whatever tools AIMU builds, so on an older AIMU the tool would be missing in
    silence and an agent would delete documents through a shell.
    """
    import importlib

    module = importlib.import_module(aimu_compat._PROBE_MODULE)
    holder = getattr(module, aimu_compat._PROBE_CLASS)
    assert callable(getattr(holder, aimu_compat._PROBE_SYMBOL))
    assert aimu_compat._PROBE_MODULE == "aimu.memory"
    assert aimu_compat._PROBE_CLASS == "DocumentStore"
    assert aimu_compat._PROBE_SYMBOL == "trash"
    assert aimu_compat._PROBE_PARAMETER is None
    assert aimu_compat._PROBE_MEMBER is None
    # 0.51.0 is published, so no probe is running ahead of a release.
    assert aimu_compat._PROBE_UNRELEASED is None


def test_the_floor_has_the_keep_alive_setting():
    """0.50.0's probe surface is the floor's job now. ``core/keep_alive.py`` skips a client without it in silence."""
    from aimu.aio import AsyncModelClient

    assert isinstance(AsyncModelClient.model_keep_alive_seconds, property)


def test_the_floor_has_the_memory_store_close_the_import_calls():
    """0.42.0's probe surface is the floor's job now. ``core/memory_import.py`` calls it after reading every memory."""
    from aimu.memory import SemanticMemoryStore

    assert callable(SemanticMemoryStore.close)


def test_the_floor_covers_the_collection_tools_the_documents_toolset_builds():
    """0.41.0's probe surface is the floor's job now.

    ``toolsets/documents.py`` imports ``make_collection_tools`` at module scope and passes it each
    collection's ``descriptions``, so both the export and that parameter are pinned here.
    """
    import inspect

    from aimu.tools.builtin import make_collection_tools

    assert "descriptions" in inspect.signature(make_collection_tools).parameters


def test_the_floor_covers_a_memory_store_close_that_releases_and_then_refuses(tmp_path):
    """What the probe's name cannot see: closing releases the store's Chroma client, a second close does
    nothing, and the facts are still there for another store to read. The import of old memories closes the
    store it opened and leaves it as it was."""
    from aimu.memory import SemanticMemoryStore
    from chromadb.api.shared_system_client import SharedSystemClient

    path = str(tmp_path / "memory")
    store = SemanticMemoryStore(persist_path=path)
    store.store("the user prefers tea")
    assert path in SharedSystemClient._identifier_to_system

    store.close()
    store.close()

    # The last client on the path closed, so Chroma stopped and forgot that path's system.
    assert path not in SharedSystemClient._identifier_to_system
    with pytest.raises(RuntimeError):
        store.search("tea")
    assert SemanticMemoryStore(persist_path=path).search("tea", n_results=1) == ["the user prefers tea"]


def _aimu_without_the_probed_module(monkeypatch):
    def import_module(name):
        raise ModuleNotFoundError(f"No module named {name!r}")

    monkeypatch.setattr(aimu_compat, "version", lambda name: AT_FLOOR)
    monkeypatch.setattr(aimu_compat.importlib, "import_module", import_module)


def test_a_checkout_claiming_the_floor_without_the_module_is_sent_to_pypi(monkeypatch):
    """With the probe's surface published, an AIMU claiming the floor and lacking it is a stale editable
    checkout, and installing the floor from PyPI is a real remedy."""
    monkeypatch.setattr(aimu_compat, "_PROBE_UNRELEASED", None)
    _aimu_without_the_probed_module(monkeypatch)
    with pytest.raises(AimuVersionError) as excinfo:
        require_aimu()
    message = str(excinfo.value)
    assert aimu_compat._PROBE_MODULE in message
    assert "--no-sources" in message
    assert "no AIMU release" not in message


def test_the_floor_covers_a_document_store_that_reads_pdfs(tmp_path):
    """What a name lookup cannot see, and silent when missing: an older store skips a PDF as unreadable
    rather than raising, so a collection of papers simply comes back empty."""
    from aimu.memory import DocumentStore

    (tmp_path / "paper.pdf").write_bytes(minimal_pdf("Alpha results"))
    store = DocumentStore(persist_path=str(tmp_path), extensions=(".md", ".pdf"))
    assert "/paper.pdf" in store.list_paths()
    assert "Alpha results" in store.read("/paper.pdf")


def test_the_floor_covers_the_index_surface_documents_build_on():
    """``LiveState.document_stores`` builds each store with an index and a shared embedding client, and the
    collection tools read its passages and its status; a store without them fails only when documents
    first build, after this preflight."""
    import inspect

    from aimu.memory import DocumentStore, IndexStatus

    parameters = inspect.signature(DocumentStore).parameters
    assert {"index_path", "embedding_client", "max_file_bytes", "extensions"} <= set(parameters)
    assert callable(DocumentStore.search_passages)
    assert callable(DocumentStore.index_status)
    assert "problems" in {field.name for field in dataclasses.fields(IndexStatus)}


def test_the_floor_covers_the_descriptions_the_documents_toolset_passes():
    """``toolsets/documents.py`` passes each collection's declared description, so a model can tell
    collections apart; a factory without the keyword raises ``TypeError`` at the first documents build."""
    import inspect

    from aimu.tools.builtin import make_collection_tools

    assert "descriptions" in inspect.signature(make_collection_tools).parameters


def test_the_floor_covers_the_compaction_module_the_probe_no_longer_grips():
    """0.40.0's probe surface is the floor's job now that ``make_collection_tools`` holds the one probe slot.
    ``core/agents.py`` imports it at module scope, so an AIMU without it fails at import, naming a module."""
    from aimu.context.compaction import chain

    assert callable(chain)


def test_the_floor_covers_masking_in_place_behind_the_compaction_module():
    """What a name lookup on the module could not see: ``mask`` keeps every message where it is and replaces old content
    with a note naming the message and ``get_message``, tool results first."""
    from aimu.context.compaction import MASK_ORDER, mask

    messages = [
        {"role": "user", "content": "task"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "search", "arguments": {}}}],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "search", "content": "word " * 400},
        {"role": "assistant", "content": "noted"},
        {"role": "user", "content": "and?"},
    ]
    masked = mask(100)(messages)
    assert len(masked) == len(messages)
    assert (
        masked[2]["content"].startswith("[Message 2, the result of search") and "get_message(2)" in masked[2]["content"]
    )
    assert MASK_ORDER[0] == "tool"


def test_the_floor_covers_get_message_coming_with_a_compaction():
    """Silent if missing: the notes would name a tool the worker does not hold. Every run with a compaction
    carries AIMU's ``get_message``, read from the agent's own history."""
    from aimu.aio import Agent
    from aimu.context.compaction import trim
    from aimu.tools.builtin import HISTORY_TOOL_NAME

    from tests.helpers import MockAsyncModelClient

    client = MockAsyncModelClient([])
    client.messages = [{"role": "user", "content": "task"}, {"role": "tool", "name": "search", "content": "found it"}]
    agent = Agent(client, compaction=trim(1000))
    tools = agent._make_tool_loop(None, None, None)._current_tools()
    (history,) = [fn for fn in tools if fn.__name__ == HISTORY_TOOL_NAME]
    assert history(1).endswith("found it")


def test_the_floor_covers_the_tool_result_the_probe_no_longer_grips():
    """Two probes back: the compaction module, which landed later in 0.40.0, took the probe slot from it. ``toolsets/image.py`` imports it at module scope, so an AIMU
    without it fails while the toolsets load, naming a symbol."""
    from aimu.tools import ToolResult

    assert str(ToolResult("drew it")) == "drew it"


def test_the_floor_covers_the_announcement_phase_the_probe_no_longer_grips():
    """Three probes back, and the floor's job since: ``channels/ui.py`` reads the member by attribute on a
    turn's first chunk, so an AIMU without it fails mid-turn naming a symbol."""
    from aimu.models import StreamingContentType

    assert "TOOL_REQUESTED" in StreamingContentType.__members__


def test_the_floor_covers_the_image_blocks_behind_tool_result():
    """What a name lookup on ``ToolResult`` could not see: a vision model's tool message carries the image, and a model
    without vision is sent the text alone. Both are silent when missing (the turn still completes)."""
    from unittest.mock import MagicMock

    from aimu.agents._tool_loop import _ToolLoop
    from aimu.tools import ToolResult

    response = ToolResult("drew it", images=[b"\x89PNG"])
    call = {"name": "draw", "arguments": {}}
    for vision, expected in ((True, list), (False, str)):
        client = MagicMock()
        client.model.supports_vision = vision
        message = _ToolLoop._tool_message(SimpleNamespace(_client=client), call, "call-0", response)
        assert isinstance(message["content"], expected)


def test_the_floor_covers_the_page_tools_the_probe_no_longer_grips():
    """0.39.0's probe surface is the floor's job since ``TOOL_REQUESTED`` took the one probe slot. An
    AIMU without it fails the first ``web`` build with an ``AttributeError``: loud, but naming a symbol."""
    from aimu.tools import builtin

    assert callable(builtin.make_page_tools)


def test_a_probe_ahead_of_every_release_is_told_no_release_has_it(monkeypatch):
    """The mechanism the page tools used before 0.39.0 shipped, kept for the next probe that runs ahead.

    A PyPI AIMU at the floor clears the version check and lacks the probe. The usual remedy, installing
    the floor from PyPI, is the install that just failed, so the message must say no release carries the
    surface yet rather than send the user round in a circle.
    """
    monkeypatch.setattr(aimu_compat, "_PROBE_UNRELEASED", "9.9.9")
    monkeypatch.setattr(aimu_compat, "version", lambda name: AT_FLOOR)
    monkeypatch.setattr(
        aimu_compat.importlib,
        "import_module",
        lambda name: SimpleNamespace(__file__="/site-packages/aimu/tools/builtin.py"),
    )
    with pytest.raises(AimuVersionError) as excinfo:
        require_aimu()
    message = str(excinfo.value)
    assert "no AIMU release" in message and "9.9.9" in message
    assert "--no-sources" not in message


def test_the_floor_covers_the_run_ids_the_probe_no_longer_grips():
    """0.36.0's probe surface is the floor's job now that ``make_page_tools`` holds the one probe slot.

    ``core/requests.py`` keys every recorded call by ``RunEvent.run_id``, and an AIMU without the field
    fails in silence (the sink raises per event and AIMU swallows it), so it stays pinned here.
    """
    import inspect

    from aimu.events import RunEvent

    assert "run_id" in inspect.signature(RunEvent).parameters


def test_the_floor_covers_the_skill_update_tool_the_probe_no_longer_grips():
    """0.32.0's probe surface is 0.33.0's floor now that ``steering`` holds the one probe slot.

    ``toolsets/skills.py`` imports ``aimu.skills.make_skill_update_tool`` at module scope to hand the
    entry agent ``update_skill``, so an AIMU without the export fails loudly at import time, which is why
    it never needed the one probe slot for its own sake; this pins it now that nothing else does.
    """
    from aimu.skills import make_skill_update_tool

    assert callable(make_skill_update_tool)


def test_the_floor_covers_the_script_write_that_leaves_skill_md_alone():
    """0.32.0's other capability, and the one a Kokua user feels: a script write that keeps a skill's
    frontmatter.

    ``add_skill_script`` used to attach a script by rewriting the whole ``SKILL.md`` from the parsed
    skill, which re-emitted ``name`` / ``description`` / ``metadata`` and dropped the rest, so a skill
    installed by ``kokua skills install`` shed its ``license`` and ``compatibility`` lines the first time
    an agent attached a script to it. A name lookup on ``write_skill_script`` says the function exists
    and nothing about what ``add_skill_script`` does with it, so the behavior is pinned here: author a
    skill by hand with optional frontmatter, attach a script, and read the file back.
    """
    import asyncio

    from aimu.skills import SkillManager, make_skill_script_tool, write_skill_script

    assert callable(write_skill_script)

    class _StubAgent:
        async def reload_skills(self):
            pass

    with tempfile.TemporaryDirectory() as tmp:
        skills_dir = Path(tmp)
        (skills_dir / "curated").mkdir()
        original = (
            "---\nname: curated\ndescription: A hand-written skill.\nlicense: Apache-2.0\n"
            "compatibility: Requires uv.\n---\n\n# Curated\n"
        )
        (skills_dir / "curated" / "SKILL.md").write_text(original, encoding="utf-8")
        manager = SkillManager(skill_dirs=[str(skills_dir)])
        tool = make_skill_script_tool(_StubAgent(), manager, skills_dir)

        asyncio.run(tool(skill_name="curated", filename="run.py", content="print(1)\n"))

        assert (skills_dir / "curated" / "scripts" / "run.py").exists()
        assert (skills_dir / "curated" / "SKILL.md").read_text() == original


def test_the_floor_covers_the_fs_group_the_probe_cannot_inspect():
    """What Kokua's two fs toolsets depend on is a group's *contents*, which no probe shape here asks.

    ``toolsets/fs.py`` excludes ``builtin.unscoped`` from ``builtin.fs`` and ``toolsets/fs_write.py``
    selects it, so the two partition one AIMU group by reach and the read-only half stays read-only
    without either module naming a tool. That rests on ``unscoped`` holding both writers: an ``unscoped``
    missing ``write_file`` would hand the read-only toolset a writer, silently, which is the whole
    failure the split exists to prevent. Asking it in the preflight needs a membership check over a list
    of *callables* matching on ``__name__``, a shape declined at 0.24.0 and 0.30.0 and declined again
    here, so it is asserted as a fact about the release instead.
    """
    from aimu.tools import builtin

    writers = {"write_file", "edit_file"}
    assert callable(builtin.select)
    assert writers <= {fn.__name__ for fn in builtin.unscoped}
    assert writers <= {fn.__name__ for fn in builtin.fs}
    assert {fn.__name__ for fn in builtin.select(builtin.fs, exclude=builtin.unscoped)} == {
        "list_directory",
        "read_file",
    }
    assert {fn.__name__ for fn in builtin.select(builtin.fs, include=builtin.unscoped)} == writers


def test_the_floor_covers_the_web_fetcher_the_probe_no_longer_grips():
    """0.30.0's probe surface is 0.31.0's floor now that ``"compaction"`` holds the one probe slot.

    ``toolsets/web.py`` is ``list(builtin.web)`` and ``workflows/critics.py`` mounts the same group for
    the reviewer, so an AIMU whose fetcher decodes every response as text poisons a context with nothing
    raised anywhere. Pinned the way every other demoted surface is: one probe slot cannot hold every
    capability the floor covers.
    """
    from aimu.tools import builtin

    assert hasattr(builtin, "get_web_content")
    assert "get_web_content" in {fn.__name__ for fn in builtin.web}


def test_the_floor_covers_the_summaries_call_the_probe_no_longer_grips():
    """0.29.0's probe surface is 0.30.0's floor now that ``get_web_content`` holds the one probe slot.

    ``ConversationBook.summaries()`` calls ``SessionStore.list_summaries`` directly, and the sidebar,
    task ownership, and the startup pointer all read through it. An AIMU without the method raises
    ``AttributeError`` on the first sidebar push rather than degrading in silence, so what the floor
    buys here is the instruction rather than the catch; it is pinned the way the two capabilities below
    are, because one probe slot cannot hold every capability the floor covers.
    """
    from pathlib import Path

    from aimu.sessions import SessionStore

    from kokua.core import conversations

    assert hasattr(SessionStore, "list_summaries")
    assert "list_summaries" in Path(conversations.__file__).read_text()


def test_the_floor_covers_the_streaming_content_type_the_probe_no_longer_grips():
    """0.28.0's probe surface is 0.29.0's floor now that ``list_summaries`` holds the one probe slot.

    ``StreamingContentType.CONTINUING`` is the phase a streamed driver yields before a round the loop
    itself injected; both producers still branch on it by name, so an AIMU predating it would still
    degrade in silence with no probe to catch it. Pinned directly against the source, the same way
    ``test_the_floor_covers_the_spec_key_the_probe_no_longer_grips`` pins ``max_iterations``: a single
    probe slot cannot hold every capability the floor has come to cover.
    """
    from pathlib import Path

    from aimu.models import StreamingContentType

    from kokua.channels import web
    from kokua.core import subagents

    assert hasattr(StreamingContentType, "CONTINUING")
    for module in (web, subagents):
        assert "StreamingContentType.CONTINUING" in Path(module.__file__).read_text()


def test_the_default_cap_matches_aimus_own():
    """``AssistantConfig.max_iterations`` restates AIMU's ``Agent`` default so four construction sites can
    pass it unconditionally. Two halves of one decision, and nothing else in the suite would notice them
    drifting: if AIMU raises its default, Kokua would quietly pin the old number for every agent.
    """
    from aimu import aio

    from kokua.config.schema import AssistantConfig

    assert AssistantConfig().max_iterations == aio.Agent.max_iterations


def test_the_declared_floor_matches_the_packaged_requirement():
    """``MINIMUM_AIMU`` and ``pyproject.toml``'s specifier have to agree, or one of them is a lie.

    They are two halves of one decision (CLAUDE.md: raise both in the same commit) and neither can
    detect the other drifting. The preflight governs a developer's sibling checkout; the specifier
    governs an installed wheel, where the preflight would pass while pip had been free to resolve
    something older. Nothing else in the suite would notice.
    """
    import tomllib
    from pathlib import Path

    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    specifiers = [d for d in pyproject["project"]["dependencies"] if d.replace("-", "_").startswith("aimu")]
    assert len(specifiers) == 1, f"expected exactly one aimu dependency, found {specifiers}"
    # Compared on the version bound alone: the extras list beside it is a separate decision that
    # moves for its own reasons, and pinning the whole string would make this fail on an extra.
    assert specifiers[0].endswith(f">={AT_FLOOR}"), (
        f"pyproject declares {specifiers[0]!r} but the preflight floor is {AT_FLOOR}"
    )


def test_every_stated_floor_matches_the_packaged_requirement():
    """The floor is also written out in prose and in CI's comments, where nothing was checking it.

    Five files tell a reader which AIMU to have: the README and the docs index open their install
    instructions with it, the changelog states it for the release and again where it narrates the
    preflight, the architecture page names it where it explains the probe, and CI's comments say what
    the `package` job proves by naming the specifier it resolves. Most had gone stale by the time this
    test was written, two floor bumps behind in one place and seven in another; the README contradicted
    itself, saying 0.28.0 in its install section and 0.31.0 two paragraphs later; and one changelog
    bullet claimed three different current floors, because each bump appended a fresh "Today the floor
    is" without retiring the last one. Compared against ``MINIMUM_AIMU`` rather than ``pyproject.toml``
    because the test above already ties those two together, so this one inherits that tie and stays
    about the prose.

    Each pattern below matches a claim about *today's* floor and nothing else, because the same files
    carry real history that is correct and has to stay put ("Needs `aimu>=0.20.0`", "**0.30.0** was the
    floor until 0.31.0"). Holding that to the current floor would demand rewriting true sentences on
    every bump, so what is pinned is the present tense: "AIMU X or newer", "Today the floor is X", "The
    floor is now X", and any specifier inside `ci.yml`, whose comments only ever describe what the
    workflow does now.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    claims = (
        # CLAUDE.md states the floor twice, as an install requirement and as the dependency
        # narrative's current-floor sentence, and it is also the file that documents this very pin.
        # It was the one file the pin named and did not cover, so the guidance claiming the
        # protection was the only guidance without it.
        ("CLAUDE.md", r"requires `aimu>=(\d+\.\d+\.\d+)`"),
        ("CLAUDE.md", r"AIMU (\d+\.\d+\.\d+) is the current floor"),
        ("README.md", r"AIMU\]\([^)]*\)\s+(\d+\.\d+\.\d+) or newer"),
        ("CHANGELOG.md", r"AIMU\]\([^)]*\)\s+(\d+\.\d+\.\d+) or newer"),
        ("docs/index.md", r"AIMU\]\([^)]*\)\s+(\d+\.\d+\.\d+) or newer"),
        ("CHANGELOG.md", r"Today the floor is \*{0,2}(\d+\.\d+\.\d+)"),
        ("docs/explanation/architecture.md", r"floor is now \*{0,2}`?aimu>=(\d+\.\d+\.\d+)"),
        (".github/workflows/ci.yml", r"aimu>=(\d+\.\d+\.\d+)"),
    )

    found = {(name, pattern): re.findall(pattern, (root / name).read_text()) for name, pattern in claims}

    # Guards the guard: every pattern is the shape of a sentence, so a rewrite could leave this test
    # quietly asserting nothing, which is the failure mode a prose check has and a symbol check does not.
    # Checked per pattern rather than on a total, since `ci.yml` states the floor twice and would
    # otherwise cover for a pattern that had stopped matching anything.
    silent = [f"{name} against {pattern!r}" for (name, pattern), versions in found.items() if not versions]
    assert not silent, "a claim stopped matching its pattern, so nothing is checking it: " + ", ".join(silent)

    stale = [
        f"{name} says {version}" for (name, _), versions in found.items() for version in versions if version != AT_FLOOR
    ]
    assert not stale, f"the floor is {AT_FLOOR}: " + ", ".join(stale)


def test_a_probe_that_checks_a_keyword_argument_still_works(monkeypatch):
    """A keyword argument is one of the three shapes, and was the one in force for 0.25.0's `events`.

    Exercised here against a stand-in rather than the live surface, because the point is the *negative*:
    where a capability is a constructor parameter, a name lookup passes over an older signature that has
    the class and not the argument. ``SkillManager(include=...)`` was this shape for 0.14.0,
    ``SkillAgent(script_env=...)`` for 0.20.0, and ``WebChannel(stream_thinking=...)`` for 0.23.0, and
    ``aio.SkillAgent.run(steering=...)`` is this shape for 0.33.0, so the quintuple keeps its historical
    name.
    """

    class SkillManagerWithoutInclude:
        def __init__(self, skill_dirs=None):
            pass

    monkeypatch.setattr(aimu_compat, "version", lambda name: AT_FLOOR)
    monkeypatch.setattr(aimu_compat, "_PROBE_CLASS", None)
    monkeypatch.setattr(aimu_compat, "_PROBE_SYMBOL", "SkillManager")
    monkeypatch.setattr(aimu_compat, "_PROBE_MEMBER", None)
    monkeypatch.setattr(aimu_compat, "_PROBE_PARAMETER", "include")
    monkeypatch.setattr(
        aimu_compat.importlib,
        "import_module",
        lambda name: SimpleNamespace(
            __file__="/somewhere/aimu/skills/__init__.py", SkillManager=SkillManagerWithoutInclude
        ),
    )
    with pytest.raises(AimuVersionError, match="include"):
        require_aimu()


def test_the_floor_covers_the_skill_agent_parameter_the_probe_no_longer_grips():
    """0.33.0's probe surface is 0.34.0's floor now that ``Inbox`` holds the one probe slot.

    ``aio.SkillAgent.run`` is the exact method a mid-turn message reaches (Kokua's entry agent is an
    ``aio.SkillAgent``), and the parameter the rename left it holding is spelled ``inbox``, not
    ``steering``. Pinned directly, the way every other demoted surface in this file is: one probe slot
    cannot hold every capability the floor has come to cover.
    """
    import inspect

    from aimu.aio import SkillAgent

    assert "inbox" in inspect.signature(SkillAgent.run).parameters
    assert "steering" not in inspect.signature(SkillAgent.run).parameters


def test_the_floor_is_0_51_0():
    from kokua.aimu_compat import MINIMUM_AIMU

    assert MINIMUM_AIMU == (0, 51, 0)


@pytest.mark.parametrize("awaited", [False, True], ids=["plain", "coroutine"])
async def test_aimus_tool_loop_tells_the_policy_which_call_it_judges(awaited):
    """0.46.0's capability, which the probe does not grip because ``core/interaction.py`` imports the
    variable at module scope, so an older AIMU fails loudly. What no import can show is that AIMU's loop
    actually *sets* it around the policy call: an AIMU exporting the variable and never setting it would
    leave every decision with no call to be recorded under, and ``HumanGate.approve`` would record
    nothing. Driven through the loop's real dispatch, since the setting happens there and nowhere else.

    The coroutine case is the one Kokua runs: its gate is ``HumanGate.approve`` bound with a partial, a
    coroutine function whose body (and so its read of the variable) runs only when AIMU awaits it. A loop
    that reset the variable between calling the policy and awaiting the result would pass the plain case
    and still leave Kokua recording nothing."""
    from aimu.aio._tool_loop import _AsyncToolLoop
    from aimu.tools import tool as aimu_tool
    from aimu.tools.approval import current_tool_call_id

    from tests.helpers import MockAsyncModelClient

    @aimu_tool
    def gated() -> str:
        """A tool for the policy to judge."""
        return "ran"

    seen: list[Optional[str]] = []

    def plain_policy(name: str, arguments: dict) -> bool:
        seen.append(current_tool_call_id.get())
        return True

    async def coroutine_policy(name: str, arguments: dict) -> bool:
        await asyncio.sleep(0)
        seen.append(current_tool_call_id.get())
        return True

    policy = coroutine_policy if awaited else plain_policy
    loop = _AsyncToolLoop(MockAsyncModelClient([]), [gated], agent_name="a", tool_approval=policy)
    result = await loop._call_plain_tool({"name": "gated", "arguments": {}}, "toolu_x")

    assert result["content"] == "ran"
    assert seen == ["toolu_x"]
    assert current_tool_call_id.get() is None


def test_the_floor_reads_a_callable_collection_source_on_every_call():
    """0.45.0's capability, which the probe does not grip because an older AIMU fails loudly on it. A whole
    ``documents`` grant passes its collections as a callable so a collection added mid-run reaches tools
    already built; an older ``make_collection_tools`` raises ``TypeError`` building them."""
    from aimu.memory import DocumentStore
    from aimu.tools.builtin import make_collection_tools

    first = DocumentStore()
    stores = {"kokua": first}
    tools = {tool.__name__: tool for tool in make_collection_tools(lambda: dict(stores))}
    later = DocumentStore()
    later.write("/a.md", "added later")
    stores["papers"] = later

    assert tools["read_document"]("/a.md", collection="papers") == "added later"


def test_the_floor_catalogs_qwen_4_and_maps_its_thinking_levels():
    """0.43.0's half of the floor. The probe does not check it (both halves fail loudly on an older AIMU), so
    this pins it. Qwen 4's chat template raises on ``medium``, which is why the mapping matters at all; the
    mapping is private in AIMU, which this test may reach into and the preflight may not."""
    from aimu.models._internal.thinking import effort_for_level
    from aimu.models.model_client import resolve_model

    for name in ("ollama:qwen4:35b-a3b", "omlx:Qwen4-35B-A3B"):
        levels = resolve_model(name).model.spec.effort_levels
        assert (effort_for_level("medium", levels), effort_for_level("high", levels)) == ("high", "xhigh")


def test_every_model_the_shipped_example_names_resolves():
    """0.44.0 removed models from AIMU's catalogs, and the example config named one of them as the bigger
    model a worker or reviewer could run on, so uncommenting it would have failed startup. Commented lines
    are read too, because they are the ones a user uncomments."""
    import re

    from aimu.models.model_client import resolve_model

    example = (Path(aimu_compat.__file__).parent / "config.example.toml").read_text()
    models = re.findall(r'^#?\s*model = "([^"]+)"', example, flags=re.MULTILINE)
    assert models, "the pattern matched nothing, so nothing is checked"
    for name in models:
        resolve_model(name)


def test_the_floor_covers_an_embedder_that_cannot_load_being_the_models_problem(tmp_path):
    """0.42.1's fix, which has no handle for the probe: a private method and a private signature. Kokua's
    embedding client builds on first use, so its failure arrives when the index first asks what model it
    is. Before 0.42.1 that read sat inside the vectors open, so the search note named the vector index and
    told the model deleting it would help, and an ``ImportError`` there failed the search outright."""
    from aimu.memory import DocumentStore
    from aimu.models import EmbeddingSpec

    class Unloadable:
        @property
        def spec(self) -> EmbeddingSpec:
            raise ImportError("No module named 'sentence_transformers'")

        def embed(self, texts, *, input_type=None):
            raise AssertionError("an embedder that cannot say what it is is never asked to embed")

    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.md").write_text("glacier melt")
    store = DocumentStore(persist_path=str(folder), index_path=str(tmp_path / "index"), embedding_client=Unloadable())

    assert [hit.path for hit in store.search_passages("glacier")] == ["/a.md"]
    status = store.index_status()
    assert [problem.kind for problem in status.problems] == ["embedding"]
    assert "embedding model could not be loaded" in status.error
    assert "delet" not in status.error
    store.close()


def test_the_floor_covers_a_trim_that_keeps_the_workers_task():
    """``compaction_for_window`` calls ``trim_messages`` with no keyword and relies on 0.39.0's default:
    the first message after the system prompt, a spawned worker's task, survives the trim. Before it, a
    compacting worker dropped its task first and nothing raised. The probe stays on ``make_page_tools``
    (see ``aimu_compat``), so this is pinned by behavior."""
    from aimu import trim_messages

    task = {"role": "user", "content": "find the release date"}
    messages = [
        {"role": "system", "content": "You are a researcher."},
        task,
        {"role": "assistant", "content": "word " * 5_000},
        {"role": "user", "content": "and?"},
        {"role": "assistant", "content": "ok"},
    ]
    trimmed = trim_messages(messages, max_tokens=500)

    assert len(trimmed) < len(messages)
    assert trimmed[1] == task


def test_the_floor_covers_the_missing_model_error_turns_report():
    """Since 0.39.0 an Ollama client no longer downloads a missing model when built, so a missing model
    reaches a turn as ``ModelNotInstalledError``, and ``core/turns.py`` builds its reply from the error's
    ``model`` and ``endpoint`` fields."""
    import inspect

    from aimu.aio import ModelNotInstalledError

    parameters = inspect.signature(ModelNotInstalledError).parameters
    assert {"model", "endpoint"} <= set(parameters)


def test_the_floor_covers_a_calculate_that_runs_no_code():
    """The shipped policy leaves ``compute.calculate`` ungated because it runs no code of the model's,
    which was false while it was ``eval`` with an empty builtins dict: the first expression here walked
    from a tuple to ``os``. No symbol dates the fix, so it is pinned by behavior instead of probed."""
    from aimu.tools.builtin import calculate

    assert calculate("().__class__.__base__.__subclasses__()").startswith("Error:")
    assert calculate("2^10").startswith("Error:")
    assert calculate("2**10") == "1024"


def test_the_floor_covers_the_note_on_a_worker_cut_off_at_its_cap():
    """How a delegating agent learns a worker's answer is partial. A private helper and a string, so it
    is pinned here by behavior rather than probed."""
    from aimu.events import RunFinished
    from aimu.tools.builtin import _RunEndingWatch, _subagent_result

    watch = _RunEndingWatch(None, "run-1")
    watch(RunFinished(run_id="run-1", ended_by="wrap_up", max_iterations=25))
    result = _subagent_result("researcher", "partial findings", watch)

    assert result.startswith("[The sub-agent 'researcher' reached its tool-use limit of 25 rounds")
    assert result.endswith("partial findings")


def test_the_floor_covers_the_topic_memory_tools_the_memory_toolset_is_made_of():
    """0.49.0's capability. An older AIMU raises ``ImportError`` when ``toolsets/memory.py`` loads: loud, so the
    probe slot stays where it is. What no import shows is the entry format, which the import of old memories
    writes and the agent then has to be able to correct."""
    from aimu.memory import DocumentStore, list_topics, render_topic
    from aimu.tools.builtin import make_topic_memory_tools

    store = DocumentStore()
    store.write("/imported.md", render_topic("imported", ["Lives in Oslo."]))
    remember, search_topics, read_topic, edit_topic = make_topic_memory_tools(store)
    assert edit_topic("imported", "Oslo", "Bergen") == "Edited imported."
    assert "Lives in Bergen." in search_topics("Bergen") and "Undated" not in read_topic("imported")
    assert list_topics(store) == ["imported"]


def test_the_floor_covers_the_timeout_a_workers_client_is_built_with():
    """0.48.0's capability, below today's floor: ``make_async_subagent_tool(timeout=...)``, which ``core/agents.py`` passes so a
    worker's client gets ``[assistant].request_timeout_seconds``. An older AIMU raises ``TypeError`` for the
    unknown argument while a conversation's agent is wired: loud, so the probe slot stays where it is. What no
    signature shows is that the value reaches the client a builder receives, which is how Kokua builds every
    worker, so this asserts that end to end, down to the httpx client the worker's requests go through."""
    from aimu.aio.tools.builtin import make_async_subagent_tool

    received = []

    def build(agent_type, client):
        received.append(client)
        raise RuntimeError("stop before running")

    spawn = make_async_subagent_tool(
        "ollama:qwen3:8b",
        agent_types={"w": {"system_message": "x"}},
        build_agent=build,
        timeout=42.0,
    )
    with pytest.raises(RuntimeError, match="stop before running"):
        asyncio.run(spawn("w", "task"))
    assert received[0]._client._client._client.timeout.read == 42.0


def test_the_floor_covers_the_builder_the_workers_are_made_through():
    """0.47.0's capability, below today's floor: ``make_async_subagent_tool(build_agent=...)``, which ``core/agents.py`` builds
    every delegated and composed worker through. An older AIMU raises ``TypeError`` for the unknown
    argument while a conversation's agent is wired: loud, so the probe slot stays on a silent capability.
    What no signature shows is that builder mode closes the spec to a label, a model, and generation
    parameters, so a key Kokua stopped sending (``inbox``, ``compaction``, ``tool_approval``,
    ``tool_groups``) is refused rather than applied by an AIMU that still accepted it."""
    import inspect

    from aimu.aio.tools.builtin import make_async_subagent_tool

    assert "build_agent" in inspect.signature(make_async_subagent_tool).parameters
    for key in ("inbox", "compaction", "tool_approval", "tool_groups"):
        with pytest.raises(ValueError):
            make_async_subagent_tool(
                "ollama:test",
                agent_types={"w": {"system_message": "x", key: None}},
                build_agent=lambda agent_type, client: None,
            )
    with pytest.raises(ValueError):
        make_async_subagent_tool("ollama:test", agent_types={"w": {"system_message": "x", "inbox": None}})


def test_the_floor_covers_the_tool_group_residency_rides():
    """``ToolGroup`` shipped in 0.37.0 beside the gate key, and residency (``core/build.py``'s
    ``tool_groups_for``) now rides it. It is the floor's job rather than the probe's because
    ``core/build.py`` imports it at module scope: a checkout without it fails loudly with ``ImportError``
    when the core is imported, after the preflight and before any conversation exists."""
    from aimu.tools import ToolGroup

    assert ToolGroup is not None


def test_aimu_still_opens_a_successful_load_result_the_way_restoring_reads_it():
    """A rebuilt agent restores only the loads whose stored result says they succeeded
    (``core/build.py``'s ``loaded_toolsets_in``), and the only record of success is AIMU's result text. If
    that text changed, every restore would quietly stop and each conversation would come back with its
    loads gone; this pins the text against a real load on AIMU's own ``Agent``."""
    import asyncio

    from aimu import aio
    from aimu.tools import ToolGroup

    from kokua.core.build import loaded_toolsets_in
    from tests.helpers import MockAsyncModelClient

    def tiny_tool() -> str:
        """Do nothing."""
        return ""

    group = ToolGroup("tiny", "a tiny group", build=lambda: [tiny_tool])
    agent = aio.Agent(MockAsyncModelClient([]), tools=[], tool_groups=[group])

    async def load_twice() -> tuple[str, str]:
        return await agent.load_tool_group("tiny"), await agent.load_tool_group("tiny")

    loaded, again = asyncio.run(load_twice())

    def stored(content: str) -> list[dict]:
        call = {"id": "a", "type": "function", "function": {"name": "load_tools", "arguments": {"name": "tiny"}}}
        return [{"role": "assistant", "tool_calls": [call]}, {"role": "tool", "tool_call_id": "a", "content": content}]

    assert loaded.startswith("Loaded 'tiny':")
    assert loaded_toolsets_in(stored(loaded)) == ["tiny"]
    assert loaded_toolsets_in(stored(again)) == []


def test_the_floor_covers_the_inbox_protocol_the_probe_no_longer_grips():
    """0.34.0's probe surface is the floor's job now that ``RunEvent.run_id`` holds the one probe slot."""
    from aimu.agents import Inbox

    assert Inbox is not None


def test_the_floor_covers_what_kokua_reads_off_0_36_0s_events():
    """Everything #22 reads off AIMU's events beyond ``run_id``, which only the floor guarantees."""
    import dataclasses

    from aimu.events import ModelTurnFinished, RequestPrepared, RunFinished

    def fields(cls):
        return {field.name for field in dataclasses.fields(cls)}

    assert {"endpoint", "payload", "run_id", "parent_run_id"} <= fields(RequestPrepared)
    assert {"stop_reason", "tool_calls", "thinking"} <= fields(ModelTurnFinished)
    assert {"ended_by", "max_iterations"} <= fields(RunFinished)


def test_aimu_still_names_a_spawned_worker_with_the_prefix_addresses_strip(monkeypatch):
    """Kokua strips `subagent-` to turn AIMU's label into the declared name a sender can type. A
    change to this convention upstream would silently rename every worker address, so it is pinned
    here as a fact about the release rather than left for the bus to discover.

    Asserted behaviorally, against a mock client, rather than against the factory's source text: AIMU's
    own suite now does exactly this (``tests/test_aio_subagent_tools.py``'s
    ``test_a_spawned_worker_opens_its_reader_under_its_own_label``), spawning through
    ``make_async_subagent_tool`` with a recording inbox and reading back the label the loop opened a
    reader under. A source-text match would break on an upstream reformat that changed nothing this
    depends on; this reads the label AIMU actually used instead.
    """
    import asyncio

    from aimu.aio.tools import builtin as aio_builtin
    from aimu.aio.tools.builtin import make_async_subagent_tool

    from tests.helpers import MockAsyncModelClient

    seen_agent_names: list[Optional[str]] = []

    class _RecordingInbox:
        def reader(self, agent: Optional[str] = None):
            seen_agent_names.append(agent)
            return lambda: []

    # The factory builds a real `Agent` per spawn already; only the client needs faking, since a real
    # model call is what the loop's own `run()` needs to reach the point where it opens a reader.
    monkeypatch.setattr(
        aio_builtin, "_fresh_async_subagent_client", lambda model, timeout=None: MockAsyncModelClient(["done"])
    )

    spawn = make_async_subagent_tool(
        "mock:mock",
        agent_types={"researcher": {"system_message": "Look things up."}},
        inbox=_RecordingInbox(),
    )
    asyncio.run(spawn("researcher", "find something"))
    assert seen_agent_names == ["subagent-researcher"]


def test_aimu_still_drains_the_inbox_after_a_rounds_dispatch_not_only_on_a_healthy_turn(monkeypatch):
    """Pins the drain AIMU messaging depends on, not merely that some drain happens.

    An earlier version of this test scripted a one-shot answer with no tool
    call at all, so it only proved AIMU drains *somewhere* during a run -- the ``TERMINAL_HEALTHY``
    branch drains once before returning, with no dispatch anywhere in the run. Skipping only the
    *after-dispatch* drain while leaving that one in place still left the whole suite green, which
    is exactly the upstream change this test exists to catch and the one it was missing.

    The after-dispatch drain is not a detail of ``current_address``: it is **the primary delivery
    window for the entire messaging feature**. A message a worker sends mid-round has to reach its
    parent on the round immediately after that round's own dispatch, or it waits for a round that may
    never come; `current_address`'s reassertion there is one more thing riding the same window, not
    the reason it exists.

    This needs a genuine ``TERMINAL_PENDING_TOOLS`` round, which the project's ``MockAsyncModelClient``
    cannot produce on its own (its ``"tool"`` response simulates one by appending messages directly,
    without ever handing AIMU's loop a real tool call to classify and dispatch). ``_PendingToolClient``
    below is the ~20-line fix: it appends a genuine ``tool_calls``-bearing assistant message once, so
    AIMU's own ``classify_terminal_turn`` calls it pending, its own ``_dispatch`` calls the real tool
    below, and only then does the loop call ``_take_message`` -- all AIMU's code, not a stand-in for
    it. The tool and the inbox share one list, so the recorded order (``"dispatch(drains_so_far=N)"``
    once, ``"drain"`` one or more times) says directly whether a drain landed after the dispatch
    rather than only before it -- and specifically whether *two* drains happened (the one right after
    this round's own dispatch, and the final round's), since one survivor sorts after the dispatch
    entry exactly the same as two would and a weaker "any drain after dispatch" check cannot tell
    them apart. Proven to fail, not merely to read as though it should: skipping the after-dispatch
    drain alone (patching ``_AsyncToolLoop._take_message`` to a no-op only on the ``TERMINAL_PENDING_
    TOOLS`` branch, while leaving the ``TERMINAL_HEALTHY`` one untouched) fails this test while the
    other 113 tests across this file, ``tests/core/test_messaging.py`` and
    ``tests/core/test_subagents.py`` stay green -- checked by hand, not committed as a mutation.
    """
    import asyncio

    from aimu.aio.tools import builtin as aio_builtin
    from aimu.aio.tools.builtin import make_async_subagent_tool
    from aimu.tools import tool as aimu_tool

    from tests.helpers import MockAsyncModelClient

    order: list[str] = []

    @aimu_tool
    def mock_tool() -> str:
        """A real tool AIMU's own dispatch calls, so an entry here means AIMU ran it, not a stand-in
        for running it. Carries how many drains had already happened, so the recorded order also
        proves dispatch precedes draining within its own round, not only that both occur somewhere."""
        order.append(f"dispatch(drains_so_far={order.count('drain')})")
        return "tool result"

    class _PendingToolClient(MockAsyncModelClient):
        """Returns a genuine ``tool_calls`` turn once, then a plain answer, so AIMU's own loop (not
        this test) decides there is a pending-tools round and dispatches it for real."""

        def __init__(self):
            super().__init__([])
            self._answered = False

        async def _chat(
            self, user_message, generate_kwargs=None, use_tools=True, stream=False, images=None, audio=None
        ):
            self._append_message({"role": "user", "content": user_message})
            if not self._answered:
                self._answered = True
                self._append_message(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {"type": "function", "function": {"name": "mock_tool", "arguments": {}}, "id": "c1"}
                        ],
                    }
                )
                return ""
            self._append_message({"role": "assistant", "content": "done"})
            return "done"

    class _RecordingInbox:
        def reader(self, agent: Optional[str] = None):
            def drain():
                order.append("drain")
                return []

            return drain

    monkeypatch.setattr(aio_builtin, "_fresh_async_subagent_client", lambda model, timeout=None: _PendingToolClient())

    spawn = make_async_subagent_tool(
        "mock:mock",
        agent_types={"researcher": {"system_message": "Look things up.", "tools": [mock_tool]}},
        inbox=_RecordingInbox(),
    )
    asyncio.run(spawn("researcher", "find something"))

    # One round dispatches the tool call, with no drain yet; the round after it drains once (the
    # window a worker's own send would have to land in); the final, tool-free round drains again on
    # its way to returning. Two drains total is the fact that matters: the break the brief called
    # realistic (skip only the drain that follows a PENDING_TOOLS dispatch, keep the one on a
    # TERMINAL_HEALTHY turn) leaves exactly one, which the weaker "a drain happened somewhere after
    # dispatch" check could not tell apart from this, since the later round's own drain still sorts
    # after the dispatch entry either way.
    assert order[0] == "dispatch(drains_so_far=0)", f"dispatch did not come first, or came after a drain: {order}"
    assert order.count("drain") >= 2, f"expected the after-dispatch drain and the final round's; got {order}"


def test_the_floor_covers_the_agent_parameter_the_probe_cannot_see():
    """The probe is a name lookup, so it cannot tell whether the loop passes the agent's name.

    Asserted here as a fact about the release rather than a shape the preflight has to learn.
    """
    import inspect

    from aimu.agents import Inbox

    assert "agent" in inspect.signature(Inbox.reader).parameters


def test_an_unimportable_aimu_carries_the_import_error(monkeypatch):
    def broken(name):
        raise ImportError("no module named aimu.agents")

    monkeypatch.setattr(aimu_compat, "version", lambda name: AT_FLOOR)
    monkeypatch.setattr(aimu_compat.importlib, "import_module", broken)
    with pytest.raises(AimuVersionError, match="no module named aimu.agents"):
        require_aimu()


def test_kokua_and_aimu_agree_on_which_stop_reasons_mean_cut_off():
    from aimu.models._internal.chat_state import TRUNCATED_STOP_REASONS

    from kokua.core.requests import OUTPUT_LIMIT_STOP_REASONS

    assert OUTPUT_LIMIT_STOP_REASONS == TRUNCATED_STOP_REASONS
