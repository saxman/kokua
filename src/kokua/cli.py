"""Command-line entry point.

Resolves an :class:`~kokua.config.AssistantConfig` from (in increasing precedence) built-in
defaults, an optional TOML config file, and command-line flags, then runs the selected front end
(default ``cli``; ``web`` and any installed plugin are also selectable). ``--list-frontends`` lists the
front-end plugins; ``--list-toolsets`` lists the whole toolset registry, which is the discovery command
for the single namespace an ``[agents.*.tools]`` table's ``available`` list draws on.

Flag defaults are the ``None`` sentinel rather than the real default value, so an unspecified flag
defers to the config file (and then the built-in default) instead of overriding it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

# Module scope, not deferred into `_export`: the busy-store test patches this exact name
# (`kokua.cli.TinyDBSessionStore`), which only works on a module-level attribute. `export` does reach
# `kokua.core` at runtime (`_resolve_export_session` below imports `kokua.core.conversations` and
# `kokua.core.turn_gate`, deferred there rather than avoided), but `aimu.sessions` itself is old, stable
# surface that predates any of the preflight's concerns: `registry/context.py` already pulls in newer
# AIMU modules than this one at module level via `from . import plugins` below, so importing it here
# adds no new risk to `config`/`skills`, which dispatch before the preflight and must stay importable
# without it.
from aimu.sessions import Session, TinyDBSessionStore

from . import plugins
from .aimu_compat import AimuVersionError, require_aimu
from kokua.config import file as settings
from kokua.config import AssistantConfig, ConfigError, MCPServerConfig
from kokua.config import settings_sources
from kokua.config.schema import ALL_TOOLSETS, DEFAULT_POLICY_SOURCE
from kokua.config.store import disambiguate_name, name_from_url

# Safe at module level, unlike kokua.core.agents below: `from . import plugins` above already imports
# kokua.toolsets, and registry.py itself imports no AIMU surface the preflight checks.
from kokua.registry.registry import ToolsetError, ToolsetRegistry, canonical_names
from .logging_setup import configure_logging

if TYPE_CHECKING:
    from kokua.core.config_check import ConfigCheck

logger = logging.getLogger(__name__)

#: What a restart replaces this process with. A module attribute so a test can patch it, since a test
#: calling the real one would replace the test runner.
execv = os.execv


def build_arg_parser(prog: str = "kokua") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="Kokua: a personal AI assistant.")

    # Plugin selection / introspection.
    parser.add_argument(
        "--frontend",
        default=None,
        help="Front end to run: 'cli' (terminal), 'web' (browser), or any installed plugin. Default: cli.",
    )
    parser.add_argument("--list-frontends", action="store_true", help="List available front ends and exit.")
    parser.add_argument(
        "--list-toolsets",
        action="store_true",
        help="List every toolset name an [agents.<name>.tools].available list may use, grouped by provider, and exit.",
    )

    parser.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help="Path to a TOML config file. Default: $KOKUA_CONFIG or $KOKUA_HOME/config.toml if present.",
    )

    # Model + behaviour.
    parser.add_argument(
        "--model",
        default=None,
        help="Model string (e.g. 'ollama:qwen3:8b'). Unset: AIMU_LANGUAGE_MODEL, else a running "
        "local model (never a cloud model); startup fails if none is found.",
    )
    parser.add_argument(
        "--system",
        default=None,
        help="Override the entry agent's system message for this run (its [agents.<name>].system_message "
        "or the [assistant].system_message fallback, whichever it would otherwise use). Does not affect "
        "a delegated worker's own declared message.",
    )
    parser.add_argument(
        "--mcp",
        action="append",
        default=None,
        metavar="URL",
        help="Remote MCP server URL whose tools the assistant should use (repeatable). Connects "
        "unauthenticated (or via OAuth on an auth challenge); for a server needing a bearer token, "
        "configure it in config.toml under [[mcp.server]] with token_env. The assistant can also "
        "connect more servers mid-session via the add_mcp_server tool.",
    )
    parser.add_argument(
        "--confirm-tools",
        default=None,
        metavar="NAMES",
        help="Comma-separated tools that require interactive confirmation before each call. Replaces only "
        "[assistant.tools].confirm for this run: [assistant.tools].review and any agent's own "
        "confirm/review pair are unaffected, so an empty value clears confirm but review still "
        "prompts. Must not name a tool already in review, or startup fails. Each entry names its "
        "toolset: 'compute' (or 'compute.*') for every tool that capability provides, "
        "'compute.execute_python' for one, with 'core' reserved for the tools no toolset provides.",
    )

    parser.add_argument(
        "--debug",
        action="store_true",
        help="Log at DEBUG for this run (overrides [logging].level) and print each agent's access summary at startup.",
    )

    # Web front-end binding (ignored by other front ends).
    parser.add_argument("--host", default=None, help="Web front end bind host. Default: 127.0.0.1")
    parser.add_argument("--port", type=int, default=None, help="Web front end bind port. Default: 8000")

    # Subcommands. Optional: with none given, the flags above drive a normal assistant run.
    subparsers = parser.add_subparsers(dest="command")
    config_parser = subparsers.add_parser("config", help="Inspect or scaffold the configuration file.")
    config_sub = config_parser.add_subparsers(dest="config_command")
    init_parser = config_sub.add_parser(
        "init", help="Write a starter config.toml (every key at its default) to the config location."
    )
    init_parser.add_argument(
        "--path",
        default=None,
        metavar="PATH",
        help="Write here instead of the default ($KOKUA_CONFIG or $KOKUA_HOME/config.toml).",
    )
    init_parser.add_argument("--force", action="store_true", help="Overwrite an existing config file.")

    check_parser = config_sub.add_parser(
        "check",
        help="Report what is wrong with the config file, and where it is behind the shipped defaults.",
    )
    check_parser.add_argument(
        "--path",
        default=None,
        metavar="PATH",
        help="Check this file instead of the default ($KOKUA_CONFIG or $KOKUA_HOME/config.toml).",
    )

    subparsers.add_parser(
        "agents",
        help="Show each agent's available tools, what is in context, and what asks before it runs.",
    )

    skills_parser = subparsers.add_parser("skills", help="List or install the skills this repository ships.")
    skills_sub = skills_parser.add_subparsers(dest="skills_command")
    skills_sub.add_parser("list", help="List the skills bundled in this repository's skills/ directory.")
    install_parser = skills_sub.add_parser(
        "install", help="Copy bundled skills into the skills folder, where the assistant discovers them."
    )
    install_parser.add_argument(
        "name",
        nargs="*",
        help="Skills to install. Installs every bundled skill when omitted.",
    )
    install_parser.add_argument(
        "--force", action="store_true", help="Overwrite a skill of the same name that is already installed."
    )

    export_parser = subparsers.add_parser(
        "export",
        help="Write a conversation to a Markdown file you can read, diff, or review.",
    )
    export_parser.add_argument(
        "conversation",
        nargs="?",
        default="latest",
        help="A conversation id, a unique leading fragment of one, or 'latest' (the default).",
    )
    export_parser.add_argument("-o", "--output", help="Where to write it. '-' writes to stdout.")
    export_parser.add_argument(
        "--full",
        action="store_true",
        help="Do not truncate long tool arguments and results.",
    )
    export_parser.add_argument(
        "--turn",
        type=int,
        metavar="N",
        help="Export turn N alone, with every request the model was sent and every response it gave.",
    )
    return parser


def _mcp_servers_from_urls(urls: list[str]) -> list[MCPServerConfig]:
    """One ``MCPServerConfig`` per ``--mcp`` URL, named by host and disambiguated against each other.

    Two URLs on one host (a service exposing several MCP endpoints under one domain) derive the same
    base name from ``name_from_url``; without disambiguating here, the second would collide with the
    first in the registry at startup with no ``--mcp``-only way to rename either. Uses the same
    ``disambiguate_name`` the ``add_mcp_server`` tool's config write applies against names already on
    file, so a name derived from one URL never depends on which of the two disambiguation call sites ran.
    """
    servers: list[MCPServerConfig] = []
    used: set[str] = set()
    for url in urls:
        name = disambiguate_name(name_from_url(url), used)
        used.add(name)
        servers.append(MCPServerConfig(url=url, name=name))
    return servers


def _cli_overrides(args: argparse.Namespace) -> dict:
    """Collect the flags the user actually passed (non-sentinel), keyed by AssistantConfig field."""
    overrides: dict = {}

    def take(field: str, value, transform=None):
        if value is not None:
            overrides[field] = transform(value) if transform else value

    take("model", args.model)
    take("system_message_override", args.system)
    take("mcp_servers", args.mcp, _mcp_servers_from_urls)
    take("default_confirm", args.confirm_tools, lambda v: [name.strip() for name in v.split(",") if name.strip()])
    take("log_level", "DEBUG" if args.debug else None)
    take("frontend", args.frontend)
    take("host", args.host)
    take("port", args.port)
    return overrides


def flag_keys(args: argparse.Namespace) -> frozenset[str]:
    """The config-file keys a flag on this command line overrides, as ``section.key``.

    A reload's report names them, because a value edited in the file does not apply while a flag wins.
    Each flag's field is mapped back through the schema to the key that field is loaded from. Two flags
    need more than the schema says. ``--mcp`` replaces the whole ``[[mcp.server]]`` array, which is parsed
    outside the schema's one-key-per-field map, so it is named by hand. ``--system`` names nothing: its
    field is no file key, and what it beats (the entry agent's opener, from that agent's own
    ``system_message`` or from ``[assistant].system_message``) depends on the agents table.
    """
    fields = _cli_overrides(args).keys()
    schema = settings.build_schema(settings_sources.build_settings_table())
    keys = {f"{section}.{key}" for (section, key), (field, *_) in schema.items() if field in fields}
    if "mcp_servers" in fields:
        keys.add("mcp.server")
    return frozenset(keys)


def resolve_config(args: argparse.Namespace) -> AssistantConfig:
    """Merge built-in defaults < config file < CLI flags into the final config.

    The settings table is built before the file is parsed, because the installed toolsets are what say
    which sections exist. Every installed entry point is therefore loaded here, on every run, which is
    what retired the old ``load_plugins`` switch: a flag that withheld names from the registry *after*
    this had already imported the code could not deliver the "do not execute third-party code" promise
    it was documented with, and its only reachable effect was to turn a working ``tools`` declaration
    into an unknown-toolset error.
    """
    config_path, _ = settings.resolve_path(args.config)
    table = settings_sources.build_settings_table()
    # Every name a section header in the file could belong to, so `load` can report one even when the
    # section sets no keys (every key commented out, as the shipped example's [planning] ships) -- a
    # toolset with no settings can never own a section, so it is excluded here rather than left for
    # `load` to always find an empty intersection against. Called through the module (not a name bound
    # at import time) for the same reason `build_settings_table` and `startup_schema` are below: a test
    # that monkeypatches `settings_sources.declaring_toolsets` has to reach every call site here, and a
    # name captured by `from ... import` at module load would keep pointing at the original.
    section_owners = tuple(
        sorted(toolset.name for toolset in settings_sources.declaring_toolsets() if toolset.settings)
    )
    from_file = settings.load(
        args.config,
        table=table,
        extra_schema=settings_sources.startup_schema(),
        declaring_names=section_owners,
    )
    # Popped rather than left in `from_file`, which is about to be spread into `overrides`: `load` and
    # this function would otherwise both hand `configured_sections` to `AssistantConfig`, one via
    # **overrides and one by name, which raises "multiple values for keyword argument".
    configured = from_file.pop("configured_sections", ())
    overrides = {"config_path": config_path, **from_file, **_cli_overrides(args)}
    config = AssistantConfig(**overrides, configured_sections=configured)
    settings_sources.seed_toolset_defaults(config)
    return config


def _init_config(args: argparse.Namespace) -> int:
    """Write the shipped example to the config location. Refuses to clobber unless --force."""
    path, _ = settings.resolve_path(args.path)
    if path.exists() and not args.force:
        print(f"config file already exists: {path} (use --force to overwrite)")
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(settings.example_text(), encoding="utf-8")
    print(f"wrote starter config: {path}")
    return 0


def _check_config(args: argparse.Namespace) -> int:
    """Report on the config file: 0 when nothing is unsafe, 1 with safety gaps, 2 when it would not start.

    Drift alone, or a profile that is not in context, exits 0. Drift does because a list shortened on purpose (design principle 6: loosening is the user's
    call) is drift for good, and a check that could never pass for a deliberate choice teaches a script
    to ignore its exit code.

    Reads and writes nothing else. There is no ``--fix`` and no migrate command: every drift this
    reports is a line a user has to decide about, and a rewrite of a hand-edited file is a worse
    failure than a report nobody acts on.
    """
    from kokua.core.config_check import check_config

    # `--path` names the file to check exactly as `config init --path` names the file to write, so it
    # stands in for `--config` here. A copy rather than a mutation, since `resolve_config` is handed the
    # same namespace by every other command.
    named = argparse.Namespace(**{**vars(args), "config": args.path or args.config})
    try:
        config = resolve_config(named)
    except (ConfigError, ToolsetError) as e:
        print(e, file=sys.stderr)
        return 2

    report = check_config(config)
    if report.invalid is not None:
        print(f"{report.path} would not start:", file=sys.stderr)
        print(report.invalid, file=sys.stderr)
        return 2
    if report.malformed or report.unheld:
        print("\n".join(format_refusals(report)), file=sys.stderr)
        return 2

    print("\n".join(format_check(report)))
    return 1 if report.gaps else 0


def format_refusals(report: "ConfigCheck") -> list[str]:
    """The lines ``kokua config check`` prints for approval entries startup would refuse."""
    count = len(report.malformed) + len(report.unheld)
    noun = "entry" if count == 1 else "entries"
    lines = [f"{report.path} would not start: startup refuses {count} approval {noun}."]
    lines += [f"  {entry.setting}: {entry.fault}" for entry in report.malformed]
    for unheld in report.unheld:
        if unheld.agent is not None:
            reason = (
                f"{unheld.entry!r} names the {unheld.toolset!r} toolset, which {unheld.agent!r} does not hold, "
                f"so this pair cannot gate it. Add {unheld.toolset!r} to [agents.{unheld.agent}.tools].available, "
                "or drop the entry."
            )
        elif unheld.on_code_default:
            reason = (
                f"{unheld.entry!r} is in the built-in list, which applies because config.toml declares none, and "
                f"names the {unheld.toolset!r} toolset, which no agent declares, so it holds nothing back. "
                f"Declare {unheld.toolset!r} for an agent, or write the list to config.toml without it."
            )
        else:
            reason = (
                f"{unheld.entry!r} names the {unheld.toolset!r} toolset, which no agent declares, so it holds "
                f"nothing back. Add {unheld.toolset!r} to an [agents.<name>.tools].available list, or drop the entry."
            )
        lines.append(f"  {unheld.setting}: {reason}")
    return lines


#: What the check cannot see, said in the output rather than left for a reader to infer: it starts
#: nothing, so every answer that needs a built toolset, a connected server, or a model is startup's.
_STARTUP_ONLY = (
    "What this cannot see, because it starts nothing: whether an approval entry matches a tool of a "
    "toolset that loads on demand, any tool name from an MCP server (its tools arrive when it "
    "connects), and whether [assistant].model names a model this machine can serve. Startup checks "
    "all three."
)


def format_check(report: "ConfigCheck") -> list[str]:
    """The lines ``kokua config check`` prints for a config that would start.

    Each group's sentences are written here rather than taken from the startup notices they share a
    record with: a notice interrupts a conversation and says one thing, and this is a report a person
    asked for, read all at once.
    """
    # Deferred for the reason `_print_toolsets` defers its import: both modules reach the AIMU surface
    # `preflight` checks, and this one must stay importable before that check runs.
    from kokua.core.approval import (
        COLLECTION_ADD_ENTRY,
        DOCUMENT_DELETE_ENTRY,
        DOCUMENT_WRITE_ENTRIES,
        FILE_READ_ENTRY,
        MEMORY_EDIT_ENTRY,
        PROFILE_WRITE_ENTRY,
        confirm_advice,
        toml_list_block,
    )
    from kokua.core.agents import deferred_profile_advice
    from kokua.core.config_check import LIFECYCLE_TOOLSET

    lines = [f"Checked {report.path}", ""]
    lines += [
        "Validity: the file parses, every agent, reviewer, and document collection checks out, and every "
        "approval entry is well formed and names a toolset its holders declare.",
        _STARTUP_ONLY,
        "",
    ]

    gaps: list[str] = []
    for ungated in report.document_writes:
        agents = ", ".join(repr(agent) for agent in ungated.agents)
        collections = ", ".join(repr(collection) for collection in ungated.collections)
        entries = "\n".join(f'    "{entry}",' for entry in DOCUMENT_WRITE_ENTRIES)
        gaps.append(
            f"Document writes are not gated for {agents}, which can write the writable collection(s) "
            f"{collections} without asking: {ungated.source} names neither document writer. To be asked "
            f"first, add these lines to {ungated.source}.confirm:\n{entries}"
        )
    for ungated in report.document_deletes:
        agents = ", ".join(repr(agent) for agent in ungated.agents)
        gaps.append(
            f"Deleting documents is not gated for {agents}, so each can move a document from a writable collection "
            f"to its .trash folder without asking. "
            + confirm_advice(ungated.source, DOCUMENT_DELETE_ENTRY, on_code_default=ungated.on_code_default)
        )
    for ungated in report.profile_writes:
        agents = ", ".join(repr(agent) for agent in ungated.agents)
        gaps.append(
            f"Profile writes are not gated for {agents}, and the profile is written into every later "
            f"system message, so one page the model reads can leave instructions that outlive the "
            f"conversation. "
            + confirm_advice(ungated.source, PROFILE_WRITE_ENTRY, on_code_default=ungated.on_code_default)
        )
    for ungated in report.memory_edits:
        agents = ", ".join(repr(agent) for agent in ungated.agents)
        gaps.append(
            f"Memory edits are not gated for {agents}, so each can change or remove what is remembered about you "
            f"without asking, and there is no undo. "
            + confirm_advice(ungated.source, MEMORY_EDIT_ENTRY, on_code_default=ungated.on_code_default)
        )
    for ungated in report.file_reads:
        agents = ", ".join(repr(agent) for agent in ungated.agents)
        gaps.append(
            f"File reads are not gated for {agents}, so each can read any file your account can without asking. "
            + confirm_advice(ungated.source, FILE_READ_ENTRY, on_code_default=ungated.on_code_default)
        )
    for ungated in report.collection_adds:
        agents = ", ".join(repr(agent) for agent in ungated.agents)
        gaps.append(
            f"Adding document collections is not gated for {agents}, so each can add a read-only folder "
            f"to config.toml without asking. "
            + confirm_advice(ungated.source, COLLECTION_ADD_ENTRY, on_code_default=ungated.on_code_default)
        )
    for section in report.undeclared_sections:
        gaps.append(
            f"config.toml has a [{section}] section, but no agent declares the {section!r} toolset, so "
            f"its settings are read by nobody and any command it offers does not exist. Add {section!r} "
            f"to an [agents.<name>.tools].available list."
        )

    drift: list[str] = []
    for missing in report.drift:
        names = ", ".join(f'"{entry}"' for entry in missing.missing)
        if missing.setting == "confirm":
            drift.append(
                'The entry agent declares available = "all", so it holds the lifecycle toolset (reload '
                f"and restart), and {missing.source} gates neither. "
                + confirm_advice(missing.source, LIFECYCLE_TOOLSET, on_code_default=missing.on_code_default)
            )
            continue
        if missing.on_code_default:
            advice = (
                f"{missing.source} declares no {missing.setting} list, so this install runs on the "
                f"built-in one, and a list naming only {names} would replace it whole. Write the full "
                f"list to config.toml:\n{toml_list_block(missing.source, missing.setting, missing.full)}"
            )
        else:
            advice = f"Add {names} to {missing.source}.{missing.setting}."
        drift.append(
            f"{missing.source}.{missing.setting} does not cover {names}, which a config "
            f"scaffolded today would have. {_DRIFT_COST[missing.setting]} {advice}"
        )

    if not report.advisories:
        lines.append("Nothing to report: no safety gaps, and no drift from the shipped defaults.")
        return lines

    if gaps:
        lines.append(f"Safety gaps ({len(gaps)})")
        for gap in gaps:
            lines += _bullet(gap)
        lines.append("")
    if drift:
        lines.append(f"Drift from the shipped defaults ({len(drift)})")
        for entry in drift:
            lines += _bullet(entry)
        lines.append("")
    if report.deferred_profiles:
        lines.append(f"Not in context ({len(report.deferred_profiles)})")
        for agent in report.deferred_profiles:
            lines += _bullet(deferred_profile_advice(agent))
        lines.append("")
    lines.append("Nothing was written: this check never edits config.toml, and there is no migration command.")
    return lines


#: Why each drifting list matters, between what is missing and what to do about it.
_DRIFT_COST = {
    "locked_config_keys": "update_config may change those keys as it stands.",
    "never_auto_approve": (
        "Each of those calls changes what may act later, so no reviewer should be able to approve one "
        "in your place (this list is read only with [security.auto_approval] on)."
    ),
}


def _bullet(text: str) -> list[str]:
    """One finding as printed lines: a dash, and every later line indented under it."""
    first, *rest = text.splitlines()
    return [f"  - {first}", *(f"    {line}" for line in rest)]


def _bundled_skills_dir() -> Optional[Path]:
    """This repository's ``skills/`` directory, or None when Kokua was not installed from a checkout.

    Deliberately outside the package and therefore outside the wheel: these skills are content, not
    Python, and shipping them inside ``src/kokua`` would put them back in the source tree they were
    moved out of. The cost is that an installed-from-PyPI Kokua has no copy, which is why the caller
    says where to get one rather than failing with a bare path.

    The one exception is the three setup skills (``about-you``, ``daily-tasks``, ``kokua-tour``), which
    ship inside the package as ``kokua/setup_skills``: a first run installs them from a wheel, so they
    cannot wait on a checkout. :func:`_skill_sources` joins them to this directory's skills.
    """
    candidate = Path(__file__).resolve().parents[2] / "skills"
    return candidate if candidate.is_dir() else None


def _skill_sources() -> dict[str, Path]:
    """Every installable skill by name: the packaged setup skills, then the checkout's own."""
    from importlib.resources import files

    roots = [Path(str(files("kokua") / "setup_skills"))]
    bundled = _bundled_skills_dir()
    if bundled is not None:
        roots.append(bundled)
    return {
        skill.name: skill
        for root in roots
        if root.is_dir()
        for skill in sorted(root.iterdir())
        if (skill / "SKILL.md").is_file()
    }


def _no_bundled_skills_message() -> str:
    return (
        "no bundled skills found: this Kokua was not installed from a source checkout, and the skills/ "
        "directory ships with the repository rather than the package. Clone or download "
        "https://github.com/saxman/kokua and run this from there, or copy skills/<name> into your skills "
        "folder yourself."
    )


def _list_skills() -> int:
    """Print the skills this repository bundles, with the description each declares."""
    sources = _skill_sources()
    if not sources:
        print(_no_bundled_skills_message())
        return 1
    print("Skills. Install with `kokua skills install <name>`.\n")
    for name in sorted(sources):
        # Read the description straight out of the frontmatter rather than parsing the whole file with
        # AIMU's loader: this runs before the preflight, so it must not import the AIMU surface.
        description = ""
        for line in (sources[name] / "SKILL.md").read_text(encoding="utf-8").splitlines():
            if line.startswith("description:"):
                description = line.partition(":")[2].strip()
                break
        print(f"  {name}: {description}")
    return 0


def _install_skills(args: argparse.Namespace) -> int:
    """Copy bundled skills into the configured skills folder. Refuses to clobber without --force."""
    import shutil

    sources = _skill_sources()
    available = sorted(sources)
    wanted = args.name or available
    unknown = [name for name in wanted if name not in available]
    if unknown:
        print(f"unknown skill(s): {', '.join(unknown)}. Available: {', '.join(available) or '(none)'}")
        return 1

    # The destination comes from the resolved config, so [paths].data_dir and $KOKUA_HOME are honoured
    # the same way the running assistant honours them, rather than being guessed at here.
    target = resolve_config(args).skills_dir
    target.mkdir(parents=True, exist_ok=True)

    installed, skipped = [], []
    for name in wanted:
        destination = target / name
        if destination.exists() and not args.force:
            skipped.append(name)
            continue
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(sources[name], destination)
        installed.append(name)

    if installed:
        print(f"installed into {target}: {', '.join(installed)}")
    if skipped:
        print(f"already installed (use --force to overwrite): {', '.join(skipped)}")
    print("\nDeclare a skill by name in an [agents.<name>.tools].available list to give that agent access to it.")
    return 0


def _print_toolsets(config: AssistantConfig) -> None:
    """Print every name an ``[agents.*]`` table may put in ``tools``, grouped by what provides it, with a
    toolset's parts (the narrower grants its config derives) beneath it.

    Grouped by provider because the single namespace deliberately hides provenance from the agent: a
    config says ``web``, not ``aimu:web``, so this command is the one place a user can learn that ``web``
    comes from AIMU, ``scheduling`` from Kokua, ``pdf`` from an installed plugin, and their own server
    from ``[[mcp.server]]``. Reads the whole registry rather than only the plugin entry points, because a
    list that omitted the built-in groups would read as "those are unavailable to you".
    """
    # Imported here, not at module level: kokua.core.agents reaches kokua.core, which imports the
    # AIMU surface `preflight` exists to check, and this module must be importable before that check runs.
    from kokua.core.agents import build_registry

    try:
        registry = build_registry(config)
    except ToolsetError as e:
        # Same reason Assistant.create translates this: a name two providers claim is a config mistake,
        # and this command is exactly where a user comes to diagnose one.
        print(e, file=sys.stderr)
        raise SystemExit(2) from None

    by_provider: dict[str, list[str]] = {}
    for name in registry:
        by_provider.setdefault(registry.providers[name], []).append(name)

    parts_of: dict[str, list[str]] = {}
    for part, (toolset, _) in registry.parts.items():
        parts_of.setdefault(toolset, []).append(part)

    print("Toolsets available to this install. Name any of these in an [agents.<name>.tools].available list.\n")
    for provider, names in by_provider.items():
        print(f"{provider}:")
        for name in sorted(names):
            print(f"  {name}: {registry[name].description}")
            if name in parts_of:
                print(f"    parts: {', '.join(sorted(parts_of[name]))}")
        print()


def format_agent_access(config: AssistantConfig, registry: ToolsetRegistry) -> list[str]:
    """The lines ``kokua agents`` prints: per agent, what it may use, what is in context, what asks first.

    Reads declarations only. Nothing is built, so this runs with the model server down and shows what the
    config says rather than what a live agent holds. An agent declaring no ``resident`` list holds every
    available toolset from its first turn, and the line says that instead of repeating the list.

    Each entry is one toolset, because that is what an agent holds; one granted through its parts carries
    them in parentheses, since they are the scope it reaches.
    """

    # Deferred for the reason `_print_toolsets` defers its import.
    from kokua.core.agents import available_for, resident_for

    def entries(names: list[str]) -> str:
        return ", ".join(names) if names else "(none)"

    lines: list[str] = []
    for name, agent in config.agents.items():
        confirm, review, source = config.approval_entries_for(name)
        labels = _granted_labels(available_for(config, registry, name), registry)
        resident = (
            entries([labels[toolset] for toolset in resident_for(config, registry, name)])
            if agent.resident is not None
            else "every available toolset"
        )
        toolsets = list(labels.values())
        available = entries(toolsets)
        if agent.available is ALL_TOOLSETS:
            available = f"all ({len(toolsets)}): {available}"
        lines += [
            name,
            f"  available: {available}",
            f"  resident:  {resident}",
            f"  confirm:   {entries(confirm)}  (from {source})",
            f"  review:    {entries(review)}  (from {source})",
            "",
        ]
    lines.append(f"composed workers, confirm (from {DEFAULT_POLICY_SOURCE}): {entries(config.default_confirm)}")
    lines.append(f"composed workers, review (from {DEFAULT_POLICY_SOURCE}): {entries(config.default_review)}")
    return lines


def _granted_labels(declared: list[str], registry: ToolsetRegistry) -> dict[str, str]:
    """Each toolset ``declared`` grants, in order, mapped to how ``kokua agents`` names it: bare when the
    toolset is named whole (the whole holds every part), else with the parts that granted it."""
    granted: dict[str, list[str]] = {}
    for entry in declared:
        toolset = registry.parts[entry][0] if entry in registry.parts else entry
        granted.setdefault(toolset, [])
        if entry in registry.parts:
            granted[toolset].append(entry)
    return {
        toolset: f"{toolset} ({', '.join(parts)})" if parts and toolset not in declared else toolset
        for toolset, parts in granted.items()
    }


def access_summary_lines(config: AssistantConfig, registry: ToolsetRegistry) -> list[str]:
    """One line per declared agent, in entries rather than resolved tool names.

    Runs at startup before anything is built, so it counts declarations, with an ``"all"`` agent expanded
    against the registry and its count shown beside the word.
    """
    # Deferred for the reason `_print_toolsets` defers its import.
    from kokua.core.agents import available_for, resident_for

    lines = []
    for name, agent in config.agents.items():
        confirm, review, source = config.approval_entries_for(name)
        available = str(len(canonical_names(available_for(config, registry, name), registry)))
        if agent.available is ALL_TOOLSETS:
            available = f"all ({available})"
        resident = len(resident_for(config, registry, name))
        line = f"{name}: {available} available, {resident} resident, {len(confirm)} confirm, {len(review)} review"
        line += f" (from {source})"
        lines.append(line)
    return lines


def print_access_summary(config: AssistantConfig, say: Optional[Callable[[str], None]] = None) -> None:
    """Log the summary, and also pass each line to ``say`` when the run logs at DEBUG.

    Always logged, so the record of what each agent could reach at startup survives in kokua.log. On the
    console it is debug output: `kokua agents` shows the same thing, in full, whenever it is wanted.
    ``say`` defaults to a bare line on stderr rather than stdout, so a front end's stdout (and a piped
    ``kokua``) stays clean. Each front end calls this itself, because only the front end knows how its
    console reads: the web front end passes its console logger so the lines match uvicorn's.

    Does nothing when the registry will not assemble (two toolsets claiming one name): startup reports
    that error itself a moment later, where the front end catches it.
    """
    from kokua.core.agents import build_registry

    try:
        registry = build_registry(config)
    except ToolsetError:
        return
    on_console = config.log_level.upper() == "DEBUG"
    for line in access_summary_lines(config, registry):
        logger.info(line)
        if on_console:
            if say is None:
                print(line, file=sys.stderr)
            else:
                say(line)


def _print_agents(config: AssistantConfig) -> None:
    """Validate the agents against the registry, then print each one's access. Builds no toolset."""
    # Deferred for the reason `_print_toolsets` defers it.
    from kokua.core.agents import build_registry, validate_agents

    try:
        registry = build_registry(config)
        validate_agents(config, registry)
    except (ConfigError, ToolsetError) as e:
        print(e, file=sys.stderr)
        raise SystemExit(2) from None
    print("\n".join(format_agent_access(config, registry)))


def _resolve_export_session(args: argparse.Namespace, config: AssistantConfig) -> tuple[Optional[Session], int]:
    """The stored session `args.conversation` names (or ``None``), and how many sessions share its
    fragment.

    Reads the store through a `ConversationBook` rather than reimplementing its prefix rule: the book's
    `resolve` already answers "does this id, or a unique leading fragment of it, name exactly one
    conversation", and a second copy of that rule here could drift from the one the rest of Kokua uses.
    Constructing one is cheap: it takes a store, a `TurnGate` whose per-conversation lock is never
    acquired (nothing here starts a turn), and a no-op active-pointer callback (an export changes no
    pointer). `'latest'` is handled separately because it names no id: it is the most recently updated
    conversation, or none, without ever minting the empty one `most_recent_or_new` would.

    The count is for wording the "nothing matched" message only, never for deciding what matched:
    `resolve` alone decides whether a fragment opens a conversation, and this count is computed only
    after it has already said no. It floors at `ID_PREFIX_MIN` the same way `resolve` does, so a
    fragment too short to resolve reads as "not found" rather than "ambiguous" even if it happens to
    prefix several keys, matching what `resolve` itself would have reported. If the two ever disagreed
    (they read the same store in the same call, so nothing should make them), the only consequence is a
    less apt sentence: this count never chooses a session.
    """
    # Deferred, not module-level: `kokua.core.conversations` reaches the AIMU surface `preflight` exists
    # to check. This helper has exactly one caller, `_export`, which itself runs only after `main()` has
    # already called `preflight()`, so the ordering is never actually at risk here. Deferred anyway so
    # importing this module (for `config` or `skills`, which dispatch before `preflight` and must stay
    # importable without it) never pays for a surface those subcommands don't touch.
    from kokua.core.conversations import ID_PREFIX_MIN, ConversationBook
    from kokua.core.turn_gate import TurnGate

    store = TinyDBSessionStore(str(config.sessions_path))
    book = ConversationBook(store, TurnGate(lambda _cid: asyncio.Lock()), config, on_active_change=lambda _cid: None)
    if args.conversation == "latest":
        # Same shape as `most_recent_or_new`: pick the winner from metadata alone, then fetch only
        # that one conversation's messages, rather than paying for every stored conversation's to
        # find the single newest.
        summaries = book.summaries()
        return (book.get(summaries[0].key) if summaries else None), 0

    session = book.resolve(args.conversation)
    if session is not None:
        return session, 0

    fragment = args.conversation.strip().strip("'\"`")
    if len(fragment) < ID_PREFIX_MIN:
        return None, 0
    match_count = len(book.matching_ids(fragment))
    return None, match_count


def _export(args: argparse.Namespace, config: AssistantConfig) -> int:
    """Render one stored conversation to Markdown and write it, or report why none was written.

    Reads the session store directly and builds nothing else: no `Assistant`, no model client, no
    agent, and no channel, which is what lets this run with the model server down. Also why this
    function lives in `cli.py` rather than reaching for `kokua.channels` or `kokua.frontends`: the
    renderer it calls, `render_markdown`, imports neither, and a CLI path that built a front end just to
    read a file back off disk would quietly make the web extra a requirement for exporting again.
    """
    from kokua.transcript_export import (
        DEFAULT_MAX_PAYLOAD_CHARS,
        export_filename,
        render_markdown,
        render_turn_markdown,
    )

    try:
        session, match_count = _resolve_export_session(args, config)
    except ValueError:
        # TinyDB rewrites the whole file on save, so a read racing the daemon's persist can land on a
        # partial one; the read then raises `json.JSONDecodeError`, which is a `ValueError` subclass, so
        # catching the parent here also catches it without a second import. Reporting a busy store is
        # the only honest answer: parsing what arrived would present half a conversation as the whole.
        print("The conversation store is busy: it is being written right now. Try again in a moment.", file=sys.stderr)
        return 2

    if session is None:
        if args.conversation == "latest":
            print("no conversations found", file=sys.stderr)
        elif match_count >= 2:
            # Distinct from "not found": resolve() itself refused to guess between several
            # conversations rather than opening the wrong one, so the fix is more of the id, not a
            # different id.
            print(
                f"'{args.conversation}' matches {match_count} conversations; use more of the id to pick one.",
                file=sys.stderr,
            )
        else:
            print(f"no conversation found matching '{args.conversation}'", file=sys.stderr)
        return 2

    if args.turn is not None:
        if args.full:
            print("note: --full has no effect with --turn; a per-turn export is always whole.", file=sys.stderr)
        try:
            markdown = render_turn_markdown(session, args.turn, payloads_path=config.payloads_path)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
        default_name = f"{session.key}.turn-{args.turn}.md"
    else:
        markdown = render_markdown(
            session,
            max_payload_chars=None if args.full else DEFAULT_MAX_PAYLOAD_CHARS,
            payloads_path=config.payloads_path,
        )
        default_name = export_filename(session.key, full=args.full)

    if args.output == "-":
        print(markdown, end="")
        return 0

    destination = Path(args.output) if args.output else config.downloads_path / default_name
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(markdown, encoding="utf-8")
    print(str(destination))
    return 0


def preflight() -> None:
    """Fail with an instruction, not a traceback, when the installed AIMU is too old.

    Shared by both console scripts. Runs before anything imports a front end, since that is what pulls
    in the AIMU surface whose absence would otherwise surface as a bare ``ImportError``.
    """
    try:
        require_aimu()
    except AimuVersionError as e:
        print(e, file=sys.stderr)
        raise SystemExit(2) from None


def _exec_restart() -> None:
    """Replace this process with a fresh run of the same command line.

    Stdin bytes the terminal channel's reader thread has read but no receive loop has consumed are lost:
    they live in this process's memory, and the exec discards it.

    Called once the event loop has returned, so every assistant has been torn down. An exec keeps the
    PID, the environment (secrets a launch wrapper exported), and the command line, and under ``uv run``
    the parent keeps waiting on the same PID. Nothing after an exec runs, ``atexit`` included, so the two
    console streams are flushed here. The file log needs nothing: its handler flushes after every record,
    and Python opens files non-inheritable, so the exec closes the descriptor.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    execv(sys.executable, sys.orig_argv)


def _exec_if_restart_requested() -> None:
    # Deferred, not module-level: `kokua.core` imports the assistant, which reaches the AIMU surface
    # `preflight` checks, and `config` and `skills` dispatch from this module before the preflight runs.
    from kokua.core.lifecycle import restart_requested

    if restart_requested():
        _exec_restart()


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()

    if args.command == "config":
        if args.config_command == "init":
            raise SystemExit(_init_config(args))
        if args.config_command == "check":
            # After the preflight, unlike `init` and `skills`, which copy files and need no AIMU: the
            # check reuses kokua.core's own validators, so it imports the surface the preflight exists
            # to check and a stale sibling would surface as an ImportError instead of the printed fix.
            preflight()
            raise SystemExit(_check_config(args))
        parser.parse_args(["config", "--help"])  # no/unknown subcommand: show config usage and exit.
        return

    # Before the preflight, like `config`: installing a skill copies files and needs no AIMU surface, so
    # it should work even when the sibling checkout is out of date.
    if args.command == "skills":
        if args.skills_command == "list":
            raise SystemExit(_list_skills())
        if args.skills_command == "install":
            raise SystemExit(_install_skills(args))
        parser.parse_args(["skills", "--help"])  # no/unknown subcommand: show usage and exit.
        return

    preflight()

    if args.list_frontends:
        for name, frontend in sorted(plugins.discover_frontends().items()):
            print(f"{name}: {frontend.description}")
        return

    # A ConfigError is a user mistake with a known fix (a missing config.toml, no [agents.*] tables, a
    # bad key), so it prints as an instruction. A traceback here would bury the one line that matters. A
    # ToolsetError joins it because resolve_config now reads the installed toolsets' settings declarations,
    # and a bad one (a reserved section name, an unsupported type) is the same kind of fixable mistake --
    # made by whoever wrote the toolset, who needs the sentence rather than a stack.
    try:
        config = resolve_config(args)
    except (ConfigError, ToolsetError) as e:
        print(e, file=sys.stderr)
        raise SystemExit(2) from None

    # After resolve_config, not before it: the registry it lists depends on the file (every
    # [[mcp.server]] name, and every skill under a configured skills_dir), so this command cannot
    # answer honestly without one.
    if args.list_toolsets:
        _print_toolsets(config)
        return

    if args.command == "agents":
        _print_agents(config)
        return

    # Also after resolve_config, for the same reason: it needs config.sessions_path and
    # config.downloads_path. Unlike running a front end, it builds no Assistant and configures no
    # logging, since reading a stored conversation back off disk needs neither.
    if args.command == "export":
        raise SystemExit(_export(args, config))

    configure_logging(config)  # rotating file log + faulthandler, before the assistant starts
    frontend = plugins.get_frontend(config.frontend)
    try:
        asyncio.run(frontend.run(config, args))
    except KeyboardInterrupt:
        pass
    except ConfigError as e:  # raised at boot, e.g. a config defining no agents or an unknown toolset
        print(e, file=sys.stderr)
        raise SystemExit(2) from None
    else:
        # Only on a normal return: an interrupt means the user wants out, whatever was pending.
        _exec_if_restart_requested()


def main_web() -> None:
    """The `kokua-web` console script, and `python -m kokua.frontends.web`: preflight, serve, then exec a restart.

    A thin wrapper rather than pointing the script straight at the web front end, because importing that
    module pulls in the AIMU surface `preflight` checks, so the check has to happen before the import
    rather than inside it.
    """
    preflight()
    from .frontends.web import serve_command_line as web_main

    # The same one-line report `main` gives a ConfigError, because the mistake and its fix do not depend
    # on which of the two console scripts the user typed. This route reaches the front end without
    # passing through `main`, so it needs its own handler rather than inheriting that one.
    try:
        web_main()
    except KeyboardInterrupt:
        pass
    except ConfigError as e:
        print(e, file=sys.stderr)
        raise SystemExit(2) from None
    else:
        # Only on a normal return, as in `main`: an interrupt means the user wants out, whatever was pending.
        _exec_if_restart_requested()


if __name__ == "__main__":
    main()
