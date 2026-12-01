"""The plugin system: front ends and toolsets discovered via Python entry points.

Kokua is modular. A **front end** runs the assistant over some transport (terminal, web, and
later Telegram/Slack); a **toolset** contributes extra agent tools. Both are discovered at
runtime from entry-point groups, so a third party adds one by publishing a package that
registers an entry point, with no change to Kokua's core:

    [project.entry-points."kokua.frontends"]
    telegram = "kokua_telegram:FRONTEND"

    [project.entry-points."kokua.toolsets"]
    weather = "my_weather_pack:TOOLSET"

The built-in `cli` / `web` front ends and the `image` toolset are registered exactly this
way in Kokua's own pyproject. A hardcoded fallback registry also lists the built-in front ends
so the app still works when run from a source checkout that hasn't been ``pip install``-ed (no
entry-point metadata yet).

``Toolset`` and ``ToolsetContext`` are re-exported here from ``kokua.toolsets``, which is where
they are defined: this module is the public surface a third party imports from, while Kokua's
own code imports them directly from ``kokua.toolsets``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from functools import cache
from importlib.metadata import entry_points
from typing import Awaitable, Callable

from kokua.registry import Toolset, ToolsetContext

FRONTEND_GROUP = "kokua.frontends"
TOOLSET_GROUP = "kokua.toolsets"

# This project's own distribution name (see kokua/__init__.py's version("kokua")). Every toolset Kokua
# ships registers under TOOLSET_GROUP exactly as a third-party plugin would; own_distribution_toolset_names
# tells those apart from a real third party's by checking which distribution registered the entry point,
# so a toolset Kokua adds later needs no update here.
_OWN_DISTRIBUTION = "kokua"

__all__ = [
    "FRONTEND_GROUP",
    "TOOLSET_GROUP",
    "FrontEnd",
    "Toolset",
    "ToolsetContext",
    "discover_frontends",
    "discover_toolsets",
    "installed_toolset_names",
    "pinned_toolset_names",
    "get_frontend",
    "own_distribution_toolset_names",
]


@dataclass(frozen=True)
class FrontEnd:
    """A way to run the assistant over a transport.

    ``run`` receives the resolved config and the parsed CLI args and drives the assistant to
    completion (it is responsible for building the channel(s) and the server lifecycle, if any).
    """

    name: str
    description: str
    run: Callable[["object", argparse.Namespace], Awaitable[None]]


def _builtin_frontends() -> dict[str, FrontEnd]:
    # Imported lazily so importing this module doesn't pull the web stack (starlette/uvicorn).
    from .frontends import cli as cli_frontend
    from .frontends import web as web_frontend

    return {cli_frontend.FRONTEND.name: cli_frontend.FRONTEND, web_frontend.FRONTEND.name: web_frontend.FRONTEND}


def _load_group(group: str) -> dict[str, object]:
    """Load every entry point in ``group``, letting an import failure surface.

    Deliberately not guarded. This used to catch everything and continue, which meant a module that
    raised on import vanished from discovery and the user was told the name was unknown, with the real
    ImportError recorded nowhere. Kokua ships no third-party code, so it carries no special handling for
    code that cannot load: whatever went wrong names the module it went wrong in.
    """
    return {ep.name: ep.load() for ep in entry_points(group=group)}


def discover_frontends() -> dict[str, FrontEnd]:
    """Return all available front ends by name (entry points, with built-ins as a fallback)."""
    found = dict(_builtin_frontends())
    found.update({name: obj for name, obj in _load_group(FRONTEND_GROUP).items() if isinstance(obj, FrontEnd)})
    return found


def get_frontend(name: str) -> FrontEnd:
    """Resolve a front end by name, raising a clear error listing the choices on a miss."""
    found = discover_frontends()
    try:
        return found[name]
    except KeyError:
        choices = ", ".join(sorted(found)) or "(none)"
        raise KeyError(f"unknown front end {name!r}; available: {choices}") from None


# Every entry-point name `discover_toolsets` saw, set by the scan it caches. Kept apart from that function's
# result because the result drops an entry point that loads to something other than a `Toolset`, and the
# drift comparison has to be between two sets of entry-point names, or that entry reads as newly installed
# for the life of the process.
_pinned_toolset_names: frozenset[str] = frozenset()


@cache
def discover_toolsets() -> dict[str, Toolset]:
    """Every installed toolset by name, from the ``kokua.toolsets`` entry-point group.

    Cached for the process, so a running process resolves against the toolsets it started with. A plugin
    installed mid-process would otherwise be imported beside modules already loaded and stale, and a
    reload, which rebuilds the assistant from a re-read config, must not change which code it builds from.
    ``installed_toolset_names`` against ``pinned_toolset_names`` is how a caller learns the installed set
    has moved since startup. Tests that install or remove an entry point call
    ``discover_toolsets.cache_clear()``.
    """
    global _pinned_toolset_names
    loaded = _load_group(TOOLSET_GROUP)
    _pinned_toolset_names = frozenset(loaded)
    return {name: obj for name, obj in loaded.items() if isinstance(obj, Toolset)}


def pinned_toolset_names() -> frozenset[str]:
    """Every entry-point name in the ``kokua.toolsets`` group as ``discover_toolsets`` found it at startup.

    Names, not toolsets: the set to compare ``installed_toolset_names`` with, which is names too.
    """
    discover_toolsets()
    return _pinned_toolset_names


def installed_toolset_names() -> frozenset[str]:
    """Names currently registered in the ``kokua.toolsets`` group, read fresh and loading nothing.

    The counterpart to ``pinned_toolset_names``: comparing the two shows plugins added or removed since
    startup, which only a restart can pick up. It reads entry-point metadata alone, so it imports no plugin
    code and is safe to call on a process that must not load anything new.
    """
    return frozenset(ep.name for ep in entry_points(group=TOOLSET_GROUP))


def own_distribution_toolset_names() -> set[str]:
    """Names in the ``kokua.toolsets`` group that Kokua's own distribution registered, not a third party's.

    ``core.agents.build_registry`` labels these as built-in toolsets and the rest as plugins, which is how
    ``--list-toolsets`` groups them and how ``core.agents.TRUST_ORDER`` ranks Kokua's own toolsets ahead of
    a third party's for an ``available = "all"`` agent. Queried independently of ``discover_toolsets`` (a second
    ``entry_points`` call) rather than folded into it, since provenance is a distinct question from "what
    is installed" and callers of ``discover_toolsets`` should not have to care about it.
    """
    return {
        ep.name for ep in entry_points(group=TOOLSET_GROUP) if ep.dist is not None and ep.dist.name == _OWN_DISTRIBUTION
    }
