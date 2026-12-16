"""Startup preflight: confirm the installed AIMU is new enough to run Kokua.

The ``aimu>=0.48.0`` requirement in ``pyproject.toml`` constrains a normal install and nothing else: uv
installs a ``[tool.uv.sources]`` path source without checking it against the specifier, so in a
development checkout the pin says nothing about the AIMU actually running. Left unchecked, an old sibling
fails as an ``ImportError`` or ``TypeError`` deep inside the composition root, naming a symbol rather
than the fix. This module checks at startup and prints the fix.

It makes two checks, because neither alone is enough:

- **The version floor** (``MINIMUM_AIMU``) catches an old checkout, including every capability that is
  not an importable symbol: a changed default, a bug fix, a new key in a payload.
- **One capability probe** catches an editable checkout whose declared version reads new enough while the
  code behind it does not, since an editable install's version says what its branch claims, not what it
  contains.

## Choosing what to probe

There is one probe slot, and these rules decide what fills it. ``tests/test_aimu_compat.py`` pins, by
behavior, what the probe cannot see; a test may author files and run loops, a preflight may not.

1. **Spend the slot on a capability that fails silently.** A missing capability that raises on its own
   at import, at agent wiring, or on a closed spec key is already loud and gains only a better message
   from a probe. One that degrades in silence (a turn that records nothing, a channel that streams
   nothing) gains the most.
2. **Never grip a private internal.** A later refactor would rename it, and the preflight would then
   refuse a newer, working AIMU. When a capability has no public handle, leave the probe where it is and
   say here what that leaves uncovered.
3. **Within a release, prefer the handle that landed last,** so a checkout that passes carries the
   earlier changes too.
4. **The capability's shape decides the check's shape.** A new export is a name lookup, on the module or,
   through ``_PROBE_CLASS``, on a class. A new keyword argument or dataclass field on something older than
   the floor is a signature check (``_PROBE_PARAMETER``). A new member of an older enum or published set
   is a membership check (``_PROBE_MEMBER``), read by name through ``__members__`` because ``in`` on an
   enum compares values. A list of callables matched by ``__name__`` would be a fourth shape; it has been
   declined each time it came up, and the test file asserts those memberships instead.
5. **A probe may run ahead of a release.** While only AIMU's main branch has the surface, keep the floor
   at the last release and set ``_PROBE_UNRELEASED`` to the coming version, so the refusal does not
   recommend a PyPI install that cannot supply it. Reset it to None once that release is published.

When a Kokua change needs a newer AIMU, raise ``MINIMUM_AIMU`` and ``pyproject.toml``'s floor in the same
commit (a test pins the two together, and the floor stated in the docs), then apply the rules above.
"""

from __future__ import annotations

import importlib
import inspect
from importlib.metadata import PackageNotFoundError, version
from typing import Optional

# The floor is 0.48.0, for `make_async_subagent_tool(timeout=...)`, which `core/agents.py` passes so every
# delegated and composed worker's client gets `[assistant].request_timeout_seconds`. An older AIMU raises
# `TypeError` for the unknown argument while a conversation's agent is wired, which is loud, so it does not
# take the probe (rule 1).
MINIMUM_AIMU = (0, 48, 0)

# The probe is `SemanticMemoryStore.close` (0.42.0), which `LiveState.close()` calls so a memory store gives
# back its share of a Chroma system. Without it, teardown raises `AttributeError` and skips releasing whatever
# follows; a `getattr` guard would turn that into a silent leak instead, so the probe moves the failure to
# startup. Later floors have not displaced it: each was loud (rule 1) or had no public handle (rule 2).
_PROBE_MODULE = "aimu.memory"
_PROBE_CLASS: Optional[str] = "SemanticMemoryStore"
_PROBE_SYMBOL = "close"
_PROBE_PARAMETER: Optional[str] = None
_PROBE_MEMBER: Optional[str] = None
#: The first AIMU release that will carry the probed surface, when no published release does yet; None
#: once one does. Set, it replaces the "install the floor from PyPI" remedy, which cannot work.
_PROBE_UNRELEASED: Optional[str] = None


class AimuVersionError(RuntimeError):
    """The installed AIMU is too old for this Kokua. Carries the fix, for a front end to print."""


def _release(text: str) -> tuple[int, ...]:
    """The leading numeric release segment of a version string, so ``0.14.0.dev1`` reads as (0, 14, 0)."""
    parts: list[int] = []
    for piece in text.split("."):
        digits = ""
        for char in piece:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _probe_name() -> str:
    """What the probe asks for, as a reader would look it up: the member when there is one, since a
    member's enum or set is older than the floor and naming that alone would say nothing."""
    return f"{_PROBE_SYMBOL}.{_PROBE_MEMBER}" if _PROBE_MEMBER is not None else _PROBE_SYMBOL


def _message(problem: str) -> str:
    floor = ".".join(str(n) for n in MINIMUM_AIMU)
    if _PROBE_UNRELEASED is not None:
        return (
            f"Kokua needs AIMU's {_probe_name()}, but {problem}. It is on AIMU's main branch and no AIMU "
            f"release contains it yet; {_PROBE_UNRELEASED} will be the first.\n"
            f"  Use the sibling checkout: confirm what it is on with git -C ../aimu log -1, pull AIMU main, "
            f"and run `uv sync --all-extras`. Installing AIMU from PyPI cannot supply it until "
            f"{_PROBE_UNRELEASED} is published."
        )
    return (
        f"Kokua needs AIMU {floor} or newer, but {problem}.\n"
        f"  Using the sibling checkout (the default here): confirm what it is actually on with "
        f"git -C ../aimu log -1, then check out or pull a branch that reaches {floor} (`main` moves "
        f"independently of this floor and is not guaranteed to have caught up), and run `uv sync "
        f"--all-extras`.\n"
        f"  Not developing AIMU? `uv sync --all-extras --no-sources` installs AIMU {floor} from PyPI "
        f"and ignores the sibling entirely."
    )


def require_aimu() -> None:
    """Raise :class:`AimuVersionError` if the installed AIMU predates what Kokua needs."""
    try:
        installed = version("aimu")
    except PackageNotFoundError:
        raise AimuVersionError(_message("AIMU is not installed")) from None

    if _release(installed) < MINIMUM_AIMU:
        raise AimuVersionError(_message(f"version {installed} is installed"))

    try:
        module = importlib.import_module(_PROBE_MODULE)
    except ImportError as e:
        raise AimuVersionError(_message(f"{_PROBE_MODULE} could not be imported ({e})")) from None
    where = getattr(module, "__file__", "an unknown path")
    holder = module
    if _PROBE_CLASS is not None:
        holder = getattr(module, _PROBE_CLASS, None)
    probed = getattr(holder, _PROBE_SYMBOL, None) if holder is not None else None
    if probed is None:
        raise AimuVersionError(
            _message(
                f"the AIMU at {where} reports version {installed} but has no {_PROBE_SYMBOL}"
                + (", so it predates that release" if _PROBE_UNRELEASED is None else "")
            )
        )
    # An enum is read by member name through `__members__`; a set has no `__members__` and is read directly.
    if _PROBE_MEMBER is not None and _PROBE_MEMBER not in getattr(probed, "__members__", probed):
        raise AimuVersionError(
            _message(
                f"the AIMU at {where} reports version {installed} but its {_PROBE_SYMBOL} has no "
                f"{_PROBE_MEMBER!r} entry" + (", so it predates that release" if _PROBE_UNRELEASED is None else "")
            )
        )
    if _PROBE_PARAMETER is None:
        return
    if _PROBE_PARAMETER not in inspect.signature(probed).parameters:
        raise AimuVersionError(
            _message(
                f"the AIMU at {where} reports version {installed} but its {_PROBE_SYMBOL} takes no "
                f"{_PROBE_PARAMETER!r} argument"
                + (", so it predates that release" if _PROBE_UNRELEASED is None else "")
            )
        )
