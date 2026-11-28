"""Commit the ledger directory with a message that names its head hash.

The message is ``ctxpack: commit ledger`` and a ``Ledger-Head`` line.
It has no timestamp and no absolute path. A clean ledger does not
create an empty commit.
"""

from __future__ import annotations

import os
import subprocess

from .prompt_wrap import ledger_head_hash


class CommitLedgerError(RuntimeError):
    """``commit-ledger`` could not stage or commit the ledger."""


def commit_message(head: str) -> str:
    """Deterministic commit message for a ledger head hash."""
    return f"ctxpack: commit ledger\n\nLedger-Head: {head}\n"


def commit_ledger(ledger_dir: str, repo: str = ".") -> str:
    """Stage ``ledger_dir`` and commit it. Return ``committed`` or ``clean``."""
    if not os.path.isdir(ledger_dir):
        raise CommitLedgerError("ledger directory does not exist")
    top = _git_ok(repo, ["rev-parse", "--show-toplevel"])
    rel = _relative(top, ledger_dir)
    _git_ok(repo, ["add", "-A", "--", rel])
    if _cached_clean(repo, rel):
        return "clean"
    head = ledger_head_hash(ledger_dir)
    _git_ok(repo, ["commit", "-m", commit_message(head), "--", rel])
    return "committed"


def _relative(top: str, ledger_dir: str) -> str:
    root = os.path.abspath(top.strip())
    ledger = os.path.abspath(ledger_dir)
    try:
        inside = os.path.commonpath([root, ledger]) == root
    except ValueError as exc:
        raise CommitLedgerError("ledger is outside the repository") from exc
    if not inside:
        raise CommitLedgerError("ledger is outside the repository")
    rel = os.path.relpath(ledger, root).replace("\\", "/")
    if rel == ".":
        raise CommitLedgerError("refusing to commit the repository root")
    return rel


def _cached_clean(repo: str, rel: str) -> bool:
    proc = _git(repo, ["diff", "--cached", "--quiet", "--", rel])
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise CommitLedgerError(_git_error(proc))


def _git_ok(repo: str, args: list[str]) -> str:
    proc = _git(repo, args)
    if proc.returncode != 0:
        raise CommitLedgerError(_git_error(proc))
    return proc.stdout


def _git(repo: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", repo, *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _git_error(proc: subprocess.CompletedProcess[str]) -> str:
    detail = (proc.stderr or proc.stdout or "").strip()
    if not detail:
        return f"git exited {proc.returncode}"
    return detail.splitlines()[0]
