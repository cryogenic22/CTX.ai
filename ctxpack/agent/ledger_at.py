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

_PREFIX = ".claude/ctx/"


def prepare_ledger(
    git: Any,
    root: Path,
    base: str,
    ledger_dir: str | os.PathLike[str] | None,
    ci: bool,
) -> tuple[Path, str, Path | None]:
    """Return ``(path, problem, cleanup)``.

    ``problem`` is ``""``, ``"missing"``, or ``"unreadable"``.
    An explicit ``ledger_dir`` is used as given. Otherwise the base
    commit's ``.claude/ctx`` is copied. Outside CI, a missing base
    ledger falls back to the working tree. In CI a missing or
    unreadable base ledger sets ``problem`` and does not fall back.
    """
    if ledger_dir is not None:
        return _explicit(Path(ledger_dir), ci)
    tmp = Path(tempfile.mkdtemp(prefix="ctxpack-ledger-"))
    status = materialize_ledger(git, base, tmp)
    if status == "ok":
        return tmp, "", tmp
    shutil.rmtree(tmp, ignore_errors=True)
    if not ci and status == "missing":
        return root / ".claude" / "ctx", "", None
    if not ci:
        return root / ".claude" / "ctx", "unreadable", None
    empty = Path(tempfile.mkdtemp(prefix="ctxpack-ledger-"))
    problem = "missing" if status == "missing" else "unreadable"
    return empty, problem, empty


def materialize_ledger(git: Any, rev: str, dest: Path) -> str:
    """Copy ``rev:.claude/ctx`` into ``dest``. Return ok, missing, or unreadable."""
    listed = _list_names(git, rev)
    if listed is None:
        return "unreadable"
    if not listed and not _tree_exists(git, rev):
        return "missing"
    dest.mkdir(parents=True, exist_ok=True)
    for name in listed:
        if not _safe(name):
            return "unreadable"
        blob = git.blob(rev, _PREFIX + name)
        if blob is None:
            return "unreadable"
        target = dest / name
        if not _inside(dest, target):
            return "unreadable"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
    return "ok"


def _explicit(path: Path, ci: bool) -> tuple[Path, str, None]:
    if path.is_dir():
        return path, "", None
    if not ci:
        return path, "", None
    problem = "missing" if not path.exists() else "unreadable"
    return path, problem, None


def _list_names(git: Any, rev: str) -> list[str] | None:
    proc = git.run(
        "ls-tree", "-r", "-z", "--name-only", rev, "--", ".claude/ctx",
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
        if rel.startswith(_PREFIX):
            names.append(rel[len(_PREFIX):])
    names.sort()
    return names


def _tree_exists(git: Any, rev: str) -> bool:
    proc = git.run("cat-file", "-t", f"{rev}:.claude/ctx", check=False)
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
