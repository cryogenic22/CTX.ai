"""Read ``.claude/ctx`` from a commit, or report that it is absent.

The directory is materialized so the existing ledger readers can open
paths. The caller deletes ``cleanup``. Nothing here is a finding.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .journal_integrity import JOURNAL

DEFAULT_REPO_LEDGER = ".claude/ctx"


def prepare_ledger(
    git: Any,
    root: Path,
    base: str,
    ledger_dir: str | os.PathLike[str] | None,
    ci: bool,
) -> tuple[Path, str, Path | None]:
    """Return ``(path, problem, cleanup)``.

    ``problem`` is ``""``, ``"missing"``, or ``"unreadable"``.
    Repository paths are read from the named commit. External paths
    keep their existing disk semantics. Outside CI, an implicit
    missing base ledger falls back to the working tree.
    """
    relative = repo_ledger_path(root, ledger_dir)
    if relative is None and ledger_dir is not None:
        return _explicit(Path(ledger_dir), ci)
    tmp = Path(tempfile.mkdtemp(prefix="ctxpack-ledger-"))
    status = materialize_ledger(git, base, tmp, relative or DEFAULT_REPO_LEDGER)
    if status == "ok":
        return tmp, "", tmp
    if ledger_dir is not None and status == "missing" and not ci:
        return tmp, "", tmp
    shutil.rmtree(tmp, ignore_errors=True)
    if ledger_dir is None and not ci and status == "missing":
        return root / ".claude" / "ctx", "", None
    if ledger_dir is None and not ci:
        return root / ".claude" / "ctx", "unreadable", None
    empty = Path(tempfile.mkdtemp(prefix="ctxpack-ledger-"))
    problem = "missing" if status == "missing" else "unreadable"
    return empty, problem, empty


def repo_ledger_path(
    root: Path, ledger_dir: str | os.PathLike[str] | None,
) -> str | None:
    """Return a repository-relative path, or None for an external ledger."""
    if ledger_dir is None:
        return DEFAULT_REPO_LEDGER
    root = Path(os.path.abspath(root))
    absolute = Path(os.path.abspath(root / ledger_dir))
    try:
        return absolute.relative_to(root).as_posix()
    except ValueError:
        return None


def materialize_ledger(
    git: Any, rev: str, dest: Path, relative: str = DEFAULT_REPO_LEDGER,
) -> str:
    """Copy a committed ledger into dest. Return ok, missing, or unreadable."""
    prefix = "" if relative == "." else relative + "/"
    listed = _list_names(git, rev, relative, prefix)
    if listed is None:
        return "unreadable"
    if not listed and not _tree_exists(git, rev, relative):
        return "missing"
    dest.mkdir(parents=True, exist_ok=True)
    for name in listed:
        if not _safe(name):
            return "unreadable"
        blob = git.blob(rev, prefix + name)
        if blob is None:
            return "unreadable"
        target = dest / name
        if not _inside(dest, target):
            return "unreadable"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
    return "ok"


def holds_ledger(git: Any, rev: str, relative: str | None) -> bool:
    """Whether git has a journal or event rows in this directory itself."""
    return relative is not None and any(
        git.entry(rev, name if relative == "." else f"{relative}/{name}")
        for name in ("events.jsonl", JOURNAL))


def follow_links(git: Any, rev: str, relative: str) -> str | None:
    """Where a checkout of ``rev`` finds ``relative``, by the links in git.

    None when that is not in the repository, or git cannot tell: a target that
    is absolute or above the root, a submodule, a loop, or nothing there.
    """
    left, found, links = relative.split("/")[::-1], list[str](), 0
    while left:
        part = left.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if not found:
                return None
            found.pop()
            continue
        path = "/".join([*found, part])
        entry = git.entry(rev, path)
        if not entry:
            return None
        if not entry.startswith("120000"):
            found.append(part)
            continue
        links += 1
        target = git.blob(rev, path) or b""
        # Longer than any system allows, or not a name at all.
        if links > 40 or not 0 < len(target) < 4096 or b"\0" in target or target[:1] == b"/":
            return None
        left.extend(os.fsdecode(target).split("/")[::-1])
    return "/".join(found) or "."


def _explicit(path: Path, ci: bool) -> tuple[Path, str, None]:
    if path.is_dir():
        return path, "", None
    if not ci:
        return path, "", None
    problem = "missing" if not path.exists() else "unreadable"
    return path, problem, None


def _list_names(git: Any, rev: str, relative: str, prefix: str) -> list[str] | None:
    proc = git.run(
        "ls-tree", "-r", "-z", "--name-only", rev, "--", f":(literal){relative}" if prefix else ".",
        check=False)
    if proc.returncode != 0:
        return None
    names: list[str] = []
    for raw in proc.stdout.split(b"\0"):
        if not raw:
            continue
        try:
            rel = raw.decode("utf-8").replace("\\", "/")
        except UnicodeError:
            return None
        if rel.startswith(prefix):
            names.append(rel[len(prefix):])
    names.sort()
    return names


def _tree_exists(git: Any, rev: str, relative: str) -> bool:
    tree = f"{rev}:{relative}" if relative != "." else f"{rev}^{{tree}}"
    proc = git.run("cat-file", "-t", tree, check=False)
    if proc.returncode != 0:
        return False
    return proc.stdout.strip() == b"tree"


def _safe(name: str) -> bool:
    if not name or name.endswith("/"):
        return False
    parts = name.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def _inside(root: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True
