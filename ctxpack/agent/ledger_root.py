"""Which directory a relative ledger path belongs to.

A hook payload's ``cwd`` is where the agent is at that moment, not the
project root: it follows ``cd``. Every hook event, the ``[capture]``
lookup and the capture-coverage scan resolve through here, so a session
keeps one ledger wherever the agent has moved to. A read command does so
only when its own directory has no ledger: see ``default_read_ledger``.

The order:

1. ``CLAUDE_PROJECT_DIR``, only when the cwd is inside it and no other
   git repository starts between the two. A variable left over from an
   outer session says nothing about an unrelated directory. It wins
   over an onboarded subfolder, so a session keeps the ledger of the
   project it was started in.
2. Inside a git repository, from the cwd up to the directory holding
   ``.git`` and never above it: the nearest directory whose own
   Claude Code or Cursor project hooks run ctxpack, else the outermost
   one that already has a ledger, else the repository root. ``.git`` may
   be a file, so a worktree or submodule is its own repository and keeps
   its own ledger.
3. Otherwise the cwd itself. Without a repository there is no trusted
   place to stop, and climbing could adopt a ledger that somebody else
   left in a shared parent such as a temporary directory. The same
   applies when the cwd is outside ``CLAUDE_PROJECT_DIR``.

Older versions could leave a stray ledger in a subdirectory. Preferring
the outermost ledger keeps such a stray from hiding the project's own
from the hooks. The stray is not merged or deleted. A subfolder onboarded
on purpose has its own hooks file, so it wins over the outer ledger.
"""

from __future__ import annotations

import json
import os
import sys

from .hook_command import is_ctxpack_command

DEFAULT_LEDGER = ".claude/ctx"
PROJECT_DIR_ENV = "CLAUDE_PROJECT_DIR"
_HOOK_FILES = (
    os.path.join(".claude", "settings.json"),
    os.path.join(".claude", "settings.local.json"),
    os.path.join(".cursor", "hooks.json"),
)


def resolve_ledger_root(cwd: str = ".", ledger: str = DEFAULT_LEDGER) -> str:
    """Directory that a relative ``ledger`` path is joined to.

    ``cwd`` comes back exactly as given when it is itself the answer, or
    when it cannot be resolved (a removed directory, an invalid path).
    """
    try:
        start = os.path.realpath(cwd)
    except (OSError, ValueError):
        return cwd
    marker = DEFAULT_LEDGER if os.path.isabs(ledger) else ledger
    chain = _repo_chain(start)

    env_dir = os.environ.get(PROJECT_DIR_ENV, "")
    if os.path.isabs(env_dir) and os.path.isdir(env_dir):
        project = os.path.realpath(env_dir)
        if _inside(start, project) and not (
                chain and chain[-1] != project
                and _inside(chain[-1], project)):
            return cwd if project == start else env_dir

    if not chain:
        return cwd
    root = next((d for d in chain if _runs_ctxpack(d)), "")
    if not root:
        root = next((d for d in reversed(chain)
                     if os.path.isdir(os.path.join(d, marker))), chain[-1])
    return cwd if root == start else root


def default_read_ledger(default: str = DEFAULT_LEDGER) -> str:
    """The ledger a read command uses when no path was given.

    A ledger in the current directory always wins. ``ctxpack checkpoint``
    writes there, and so may the hooks of a session started there, and
    nothing on disk tells those from a stray. The project's ledger is
    used only when the current directory has none. When both exist, the
    one that was not read is named on stderr.
    """
    root = resolve_ledger_root(".", default)
    if root == ".":
        return default
    found = os.path.join(root, default)
    if not os.path.isdir(found):
        return default
    if os.path.isdir(default):
        print(f"note: using {default} in the current directory; the project "
              f"ledger {found} was not read (pass --ledger to read it)",
              file=sys.stderr)
        return default
    return found


def _inside(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath([path, parent]) == parent
    except ValueError:  # different drives
        return False


def _repo_chain(start: str) -> list[str]:
    """``start`` and its parents up to the one holding ``.git``.

    Empty outside a repository. A repository rooted at the home directory
    (tracked dotfiles) is not a project, so it does not count either.
    """
    home = os.path.realpath(os.path.expanduser("~"))
    chain: list[str] = []
    cur = start
    while cur != home:
        chain.append(cur)
        if os.path.exists(os.path.join(cur, ".git")):
            return chain
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return []


def _runs_ctxpack(directory: str) -> bool:
    """True when a project hooks file here has a ctxpack hook.

    Only the ``hooks`` value counts. A permission rule that allows a
    ctxpack command does not make the directory a project of its own.
    """
    for name in _HOOK_FILES:
        path = os.path.join(directory, name)
        try:
            with open(path, encoding="utf-8-sig") as handle:
                data = json.load(handle)
        except (OSError, ValueError, RecursionError):
            continue  # unreadable or malformed: no hook runs from it
        pending = [data.get("hooks")] if isinstance(data, dict) else []
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, str) and is_ctxpack_command(value):
                return True
    return False
