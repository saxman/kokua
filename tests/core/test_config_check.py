"""`kokua config check`'s records: what it calls invalid, what it calls a gap, and what it calls drift.

The sentences those records are printed as are `cli.format_check`'s, covered in tests/test_cli.py.
"""

from __future__ import annotations

import pytest

from kokua.config import file as settings
from kokua.config.schema import DEFAULT_LOCKED_CONFIG_KEYS, DEFAULT_NEVER_AUTO_APPROVE
from kokua.core.config_check import LIFECYCLE_TOOLSET, check_config

ALL_TOOLSETS_ENTRY_AGENT = (
    'available = ["memory", "profile", "documents", "skills", "config", "mcp", "scheduling", '
    '"conversations", "planning", "capabilities", "time", "benchmark", "messaging", "lifecycle", '
    '"web", "fs", "fs_write", "compute"]'
)


def _checked(tmp_path, transform=lambda text: text):
    """The report for the shipped example with ``transform`` applied, read back through the real CLI path."""
    from kokua.cli import build_arg_parser, resolve_config

    path = tmp_path / "config.toml"
    path.write_text(transform(settings.example_text()), encoding="utf-8")
    config = resolve_config(build_arg_parser().parse_args(["--config", str(path)]))
    return check_config(config)


def _without(block: str, *entries: str):
    """A transform dropping each ``entries`` line from the shipped example's ``block`` list.

    Scoped to the one list, because the shipped example names several entries in more than one of them
    (``documents.add_document_collection`` is in ``confirm`` and in ``never_auto_approve``), and a test
    about one list must not silently edit another.
    """

    def transform(text: str) -> str:
        opening = f"{block} = [\n"
        assert opening in text, f"the shipped example lost its {block} list"
        start = text.index(opening)
        end = text.index("]\n", start)
        listed = text[start:end]
        for entry in entries:
            line = f'    "{entry}",\n'
            assert line in listed, f"the shipped example's {block} no longer names {entry}"
            listed = listed.replace(line, "", 1)
        return text[:start] + listed + text[end:]

    return transform


def test_a_fresh_config_init_file_has_nothing_to_report(tmp_path):
    """The file `kokua config init` writes is what every other check here is a departure from, so a
    finding against it means either the example or this check has drifted."""
    report = _checked(tmp_path)

    assert report.invalid is None
    assert not report.broken
    assert report.advisories == 0


def test_an_unknown_toolset_is_invalid_and_names_itself(tmp_path):
    report = _checked(tmp_path, lambda text: text.replace('"benchmark",', '"nope",', 1))

    assert report.broken
    assert "nope" in report.invalid


def test_a_config_with_no_entry_agent_table_is_invalid(tmp_path):
    report = _checked(tmp_path, lambda text: text.replace('agent = "assistant"', 'agent = "missing"', 1))

    assert report.broken
    assert "missing" in report.invalid


def test_a_malformed_approval_entry_is_reported_with_the_resolvers_own_fault(tmp_path):
    """A shape no toolset could ever match needs no tool names to refuse, so it is one startup error
    this check reaches offline."""
    report = _checked(tmp_path, lambda text: text.replace('"mcp.add_mcp_server",', '"mcp.add_*_server",', 1))

    assert report.broken
    (malformed,) = report.malformed
    assert malformed.setting == "[assistant.tools].confirm"
    assert malformed.entry == "mcp.add_*_server"
    assert "'*' inside a name" in malformed.fault


@pytest.mark.parametrize("pattern", ["assistant.tools.*", "documents.embedding_model"])
def test_a_missing_lock_pattern_is_drift(tmp_path, pattern):
    report = _checked(tmp_path, _without("locked_config_keys", pattern))

    (drift,) = [entry for entry in report.drift if entry.setting == "locked_config_keys"]
    assert drift.missing == (pattern,)
    assert drift.source == "[security]"
    assert drift.full[-1] == pattern


def test_a_broader_lock_pattern_covers_a_narrower_default(tmp_path):
    """Asked through `locked_by`, the matcher update_config itself consults, so a file that refuses
    every write is not told to add the nine patterns it already refuses."""
    report = _checked(
        tmp_path,
        lambda text: text.replace("\n".join(f'    "{pattern}",' for pattern in DEFAULT_LOCKED_CONFIG_KEYS), '    "*",'),
    )

    assert [entry for entry in report.drift if entry.setting == "locked_config_keys"] == []


def test_a_missing_floor_entry_is_drift(tmp_path):
    report = _checked(tmp_path, _without("never_auto_approve", "documents.add_document_collection"))

    (drift,) = [entry for entry in report.drift if entry.setting == "never_auto_approve"]
    assert drift.missing == ("documents.add_document_collection",)
    assert drift.on_code_default is False


def test_a_floor_entry_covered_by_its_whole_toolset_is_not_drift(tmp_path):
    """`documents` holds back every tool the toolset provides, this one included, so a file naming the
    capability is not told to name the tool."""
    report = _checked(
        tmp_path,
        lambda text: text.replace('    "documents.add_document_collection",\n', '    "documents",\n', 1),
    )

    assert [entry for entry in report.drift if entry.setting == "never_auto_approve"] == []


def test_lifecycle_gating_is_drift_only_for_an_all_entry_agent(tmp_path):
    """An agent listing `lifecycle` by name declared it deliberately; one declaring `"all"` was handed
    reload and restart by an upgrade, with nothing in its config to show it."""
    drop_gates = _without("confirm", "lifecycle")
    drop_floor = _without("never_auto_approve", "lifecycle")

    declared = _checked(tmp_path, lambda text: drop_floor(drop_gates(text)))
    assert declared.drift == ()

    def with_all(text: str) -> str:
        text = text.replace(ALL_TOOLSETS_ENTRY_AGENT, 'available = "all"', 1)
        return drop_floor(drop_gates(text))

    report = _checked(tmp_path, with_all)
    confirm, floor = sorted(report.drift, key=lambda entry: entry.setting)
    assert confirm.setting == "confirm" and confirm.missing == (LIFECYCLE_TOOLSET,)
    assert confirm.source == "[assistant.tools]"
    assert floor.setting == "never_auto_approve" and floor.missing == (LIFECYCLE_TOOLSET,)


def test_a_reviewed_lifecycle_call_is_not_an_ungated_one(tmp_path):
    """What the gate is for is that nobody reloads without a decision, and a `review` entry falls back
    to the user, so it counts as gating. Which list to write it to is the advice's question.

    Nor is the floor told to add `lifecycle`: startup refuses a review list reaching the floor once
    auto-approval is on, so that advice would fail the next start."""

    def with_all_and_review(text: str) -> str:
        text = text.replace(ALL_TOOLSETS_ENTRY_AGENT, 'available = "all"', 1)
        text = _without("confirm", "lifecycle")(text)
        text = _without("never_auto_approve", "lifecycle")(text)
        return text.replace('    "fs_write",\n', '    "fs_write",\n    "lifecycle",\n', 1)

    report = _checked(tmp_path, with_all_and_review)

    assert report.drift == ()


def test_naming_each_lifecycle_tool_counts_as_gating_it(tmp_path):
    """A list naming a toolset's tools one by one has decided about that toolset, the precedent
    `core/approval.py` sets for document writes, so it is never told the toolset is not gated."""
    per_tool = '    "lifecycle.reload",\n    "lifecycle.restart",\n'

    def with_all_per_tool(text: str) -> str:
        text = text.replace(ALL_TOOLSETS_ENTRY_AGENT, 'available = "all"', 1)
        text = _without("confirm", "lifecycle")(text)
        text = _without("never_auto_approve", "lifecycle")(text)
        text = text.replace('    "profile.update_profile",\n', f'    "profile.update_profile",\n{per_tool}', 1)
        return text.replace("never_auto_approve = [\n", 'never_auto_approve = [\n    "lifecycle.reload",\n', 1)

    report = _checked(tmp_path, with_all_per_tool)

    assert report.drift == ()


def _without_mcp(text: str) -> str:
    """The shipped example with ``mcp`` declared by no agent and gone from every approval list."""
    text = text.replace('"config", "mcp", ', '"config", ', 1)
    text = _without("confirm", "mcp.add_mcp_server")(text)
    return _without("never_auto_approve", "mcp.add_mcp_server")(text)


def test_a_floor_entry_for_a_toolset_no_agent_declares_is_not_suggested(tmp_path):
    """With auto-approval on, startup refuses a floor entry that holds nothing back, so suggesting one
    for a toolset nobody declares would turn drift advice into a failed start."""
    report = _checked(tmp_path, _without_mcp)

    assert report.drift == ()
    assert not report.broken


def test_a_floor_entry_a_review_list_reaches_is_not_suggested(tmp_path):
    """Startup's refusal for a review list reaching the floor tells the user to take the entry out of
    the floor, so this check must not tell them to put it back."""

    def reviewed(text: str) -> str:
        text = _without("confirm", "mcp.add_mcp_server")(text)
        text = _without("never_auto_approve", "mcp.add_mcp_server")(text)
        return text.replace('    "fs_write",\n]', '    "fs_write",\n    "mcp",\n]', 1)

    report = _checked(tmp_path, reviewed)

    assert report.drift == ()


def test_an_entry_naming_a_toolset_no_agent_declares_fails_like_startup(tmp_path):
    """Startup refuses it ("no agent declares"), and deciding that needs no tool names."""
    report = _checked(tmp_path, lambda text: text.replace('"config", "mcp", ', '"config", ', 1))

    assert report.broken
    (unheld,) = report.unheld
    assert (unheld.setting, unheld.entry, unheld.toolset) == ("[assistant.tools].confirm", "mcp.add_mcp_server", "mcp")
    assert unheld.agent is None
    assert unheld.on_code_default is False


def test_the_floor_is_checked_for_unheld_entries_only_with_auto_approval_on(tmp_path):
    """Startup resolves never_auto_approve only when auto-approval is enabled, so that is the only case
    this check may refuse it in."""

    def floor_only(text: str) -> str:
        text = text.replace('"config", "mcp", ', '"config", ', 1)
        return _without("confirm", "mcp.add_mcp_server")(text)

    assert not _checked(tmp_path, floor_only).broken

    report = _checked(tmp_path, lambda text: floor_only(text).replace("enabled = false", "enabled = true", 1))
    (unheld,) = report.unheld
    assert unheld.setting == "[security].never_auto_approve"
    assert unheld.entry == "mcp.add_mcp_server"


def test_an_agents_own_pair_naming_a_toolset_it_does_not_hold_is_refused(tmp_path):
    def own_pair(text: str) -> str:
        text = text.replace('"config", "mcp", ', '"config", ', 1)
        text = _without("confirm", "mcp.add_mcp_server")(text)
        return text.replace(
            ALL_TOOLSETS_ENTRY_AGENT.replace('"config", "mcp", ', '"config", '),
            ALL_TOOLSETS_ENTRY_AGENT.replace('"config", "mcp", ', '"config", ') + '\nconfirm = ["mcp"]\nreview = []',
            1,
        )

    report = _checked(tmp_path, own_pair)

    (unheld,) = report.unheld
    assert unheld.agent == "assistant"
    assert unheld.setting == "[agents.assistant.tools].confirm"


def test_drift_is_not_a_gap(tmp_path):
    """A list shortened on purpose is drift for good, so drift is counted apart from the gaps that set
    a nonzero exit."""
    report = _checked(tmp_path, _without("locked_config_keys", "agents.*"))

    assert report.drift
    assert report.gaps == 0
    assert report.advisories == len(report.drift)


def test_a_file_with_no_security_table_is_told_to_write_the_whole_floor(tmp_path):
    """Adding one entry to a list nobody wrote replaces the built-in list whole, so the record carries
    what that list should read as rather than only what is missing."""

    def no_security(text: str) -> str:
        start = text.index("[security]\n")
        # The header, not the mention of it in the comment above the review list.
        end = text.index("[security.auto_approval]\n", start)
        return text[:start] + text[end:].replace(ALL_TOOLSETS_ENTRY_AGENT, 'available = "all"', 1)

    report = _checked(tmp_path, no_security)

    (floor,) = [entry for entry in report.drift if entry.setting == "never_auto_approve"]
    assert floor.on_code_default is True
    assert floor.full == (*DEFAULT_NEVER_AUTO_APPROVE, LIFECYCLE_TOOLSET)


def test_the_ungated_notices_are_the_startup_records_not_a_second_opinion(tmp_path):
    """The three `ungated_*` functions are called, not reimplemented: a writable collection with no
    document writer named in the policy is the same record `Assistant.start` raises its notice from."""
    from kokua.core.approval import ungated_document_writes
    from kokua.core.agents import build_registry

    vault = tmp_path / "notes"
    vault.mkdir()

    def writable_vault(text: str) -> str:
        text = _without("confirm", "documents.save_document", "documents.edit_document")(text)
        return text + f'\n[[documents.collection]]\nname = "notes"\npath = "{vault}"\nwritable = true\n'

    from kokua.cli import build_arg_parser, resolve_config

    path = tmp_path / "config.toml"
    path.write_text(writable_vault(settings.example_text()), encoding="utf-8")
    config = resolve_config(build_arg_parser().parse_args(["--config", str(path)]))

    report = check_config(config)

    assert report.document_writes == tuple(ungated_document_writes(config, build_registry(config)))
    assert report.document_writes[0].collections == ("notes",)
    assert report.advisories >= 1


def test_a_section_no_agent_declares_is_reported(tmp_path):
    """The same answer `Assistant.start` logs its warning from: settings nothing reads."""
    report = _checked(tmp_path, lambda text: text.replace("# [github_backup]", "[github_backup]", 1))

    assert report.undeclared_sections == ("github_backup",)
    assert report.advisories == 1


def test_a_gate_on_a_retired_memory_tool_is_malformed(tmp_path):
    def old(text: str) -> str:
        return text.replace('    "memory.edit_topic",\n', '    "memory.store_memory",\n', 1)

    (malformed,) = _checked(tmp_path, old).malformed
    assert malformed.entry == "memory.store_memory" and "memory.remember" in malformed.fault


def test_an_ungated_memory_edit_is_a_gap(tmp_path):
    report = _checked(tmp_path, _without("confirm", "memory.edit_topic"))
    assert [found.agents for found in report.memory_edits] == [("assistant",)]
    assert report.gaps == 1


def test_an_ungated_document_delete_is_a_gap(tmp_path):
    from kokua.cli import format_check

    report = _checked(tmp_path, _without("confirm", "documents.delete_document"))
    assert [found.agents for found in report.document_deletes] == [("assistant",)]
    assert report.gaps == 1
    assert 'add "documents.delete_document" to [assistant.tools].confirm' in "\n".join(format_check(report))


def test_a_deferred_profile_is_an_advisory_and_not_a_gap(tmp_path, monkeypatch):
    """It costs the user something they were promised, but nothing is unsafe, so a script's exit code stays 0."""
    monkeypatch.setenv("KOKUA_HOME", str(tmp_path))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "profile.md").write_text("Name: Ana")
    report = _checked(
        tmp_path, lambda text: text.replace('resident = ["memory", "profile", ', 'resident = ["memory", ')
    )
    assert report.deferred_profiles == ("assistant",)
    assert report.advisories == 1 and report.gaps == 0


def test_ungated_file_reads_are_a_gap(tmp_path):
    report = _checked(tmp_path, _without("confirm", "fs"))
    assert [found.agents for found in report.file_reads] == [("assistant",)]
    assert report.gaps == 1
