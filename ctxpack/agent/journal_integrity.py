"""Verify checkpoint journal links and the session files they name."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, NoReturn

from .ledger import (
    ASIDE_SUFFIX, GIST_SUFFIX, PENDING_SUFFIX, SESSION_PREFIX, STAGED, UnsafeSessionId,
    _read_text, _replace_file, atomic_write_text, committed_paths,
    ledger_stem, legacy_stem, live_gist_stem, pending_committed, pending_gist_text,
    rewrite_text, session_ctx_name, settle_events_text, text_digest as _text_digest,
)

JOURNAL = "checkpoints.jsonl"
_ZERO = "0" * 64
_LF = b"\n"
_SESSION_FILE = re.compile(r"session-[A-Za-z0-9._-]+\.ctx\Z")
_WAITING = re.compile(r"(session-([A-Za-z0-9._-]+)(\.ctx|-gist\.md))\.pending\Z")
_ASIDE = re.compile(r"session-[A-Za-z0-9._-]+\.ctx\.aside-([0-9a-f]{64})(?:-[0-9]+)?\Z")


@dataclass(frozen=True)
class IntegrityReport:
    issues: tuple[str, ...] = ()
    unhashed: int = 0
    # Session files whose latest row is committed but whose new text still
    # waits in the pending file. The next checkpoint puts it in place.
    pending: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.issues


def journal_bytes(directory: Path) -> bytes:
    try:
        return (directory / JOURNAL).read_bytes()
    except FileNotFoundError:
        return b""


def _lines(data: bytes) -> Iterator[tuple[int, bytes]]:
    chunks = data.split(b"\n")
    for number, raw in enumerate(chunks, 1):
        line = raw.removesuffix(b"\r") if number < len(chunks) else raw
        if line.strip():
            yield number, line


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError(value)


def _row(line: bytes) -> dict[str, Any]:
    value = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("journal row must be a JSON object")
    return value


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse(data: bytes) -> tuple[list[tuple[int, dict]], list[str], str]:
    """Scan links by hashing only stored bytes. Return rows, issues, next prev."""
    legacy = hashlib.sha256()
    previous = _ZERO
    chained = False
    rows: list[tuple[int, dict]] = []
    issues = []
    for number, line in _lines(data):
        try:
            row = _row(line)
        except (ValueError, RecursionError):
            issues.append(f"invalid journal row {number}")
        else:
            if "prev" in row:
                if row["prev"] != previous:
                    issues.append(f"chain break at row {number}")
                chained = True
            elif chained:
                issues.append(f"legacy journal row {number} after chain start")
            rows.append((number, row))
        # Damaged lines still contribute their exact bytes to the next link.
        if chained:
            previous = _digest(line)
        else:
            legacy.update(line + b"\n")
            previous = legacy.hexdigest()
    return rows, issues, previous


def next_journal_link(ledger_dir: str) -> tuple[str, str]:
    """Return (separator, prev) while the checkpoint writer holds the lock."""
    directory = Path(ledger_dir)
    if (directory / JOURNAL).is_symlink():
        raise ValueError("journal is a symbolic link")
    data = journal_bytes(directory)
    separator = "\n" if data and not data.endswith(_LF) else ""
    _, _, previous = _parse(data + separator.encode("ascii"))
    return separator, previous


def journal_extension_issue(base: bytes, head: bytes) -> str | None:
    """Check exact committed bytes, including line endings and blank lines."""
    if not head.startswith(base):
        index = next((i for i, pair in enumerate(zip(base, head)) if pair[0] != pair[1]),
                     len(head))
        return f"journal rewritten before row {base.count(_LF, 0, index) + 1}"
    suffix = head[len(base):]
    if base and not base.endswith(_LF) and suffix and not suffix.startswith(_LF):
        return f"journal rewritten before row {base.count(_LF) + 1}"
    offset = base.count(b"\n")
    for number, line in _lines(suffix):
        try:
            row = _row(line)
        except (ValueError, RecursionError):
            continue  # Reported by the head integrity check.
        if "prev" not in row:
            return f"unchained journal append at row {offset + number}"
    return None


def _safe_name(name: object) -> bool:
    return isinstance(name, str) and ".." not in name and bool(_SESSION_FILE.fullmatch(name))


def _retired(directory: Path) -> set[str]:
    from .retention import RECEIPT_SCHEMA, RETENTION_LOG

    try:
        receipt = directory / RETENTION_LOG
        if receipt.is_symlink():
            return set()
        stored = receipt.read_bytes()
    except OSError:
        return set()
    deleted: set[str] = set()
    for _, line in _lines(stored):
        try:
            row = _row(line)
        except (ValueError, RecursionError):
            continue
        if row.get("schema") == RECEIPT_SCHEMA and isinstance(row.get("deleted"), list):
            # A first checkpoint can be retired while only its pending file exists.
            names = (item.removesuffix(PENDING_SUFFIX) for item in row["deleted"]
                     if isinstance(item, str))
            deleted.update(name for name in names if _safe_name(name))
    return deleted


def _legacy_names(row: dict) -> tuple[str, ...]:
    session = row.get("session")
    if not isinstance(session, str):
        return ()
    try:
        stems = (ledger_stem(session), legacy_stem(session))
    except UnsafeSessionId:
        return ()
    return tuple(dict.fromkeys(session_ctx_name(stem) for stem in stems if stem))


def verify_journal_integrity(ledger_dir: str | os.PathLike[str]) -> IntegrityReport:
    """Read the ledger and validate the chain and the latest named file hashes.

    This takes no lock, so a checkpoint can land between two of its reads and
    look like a mismatch. Issues are therefore reported from a second read.
    Damage at rest gives the same answer twice.
    """
    report = _read_and_check(Path(ledger_dir))
    return report if report.ok else _read_and_check(Path(ledger_dir))


def _read_and_check(directory: Path) -> IntegrityReport:
    try:
        paths = sorted(directory.glob("session-*.ctx"))
        if (directory / JOURNAL).is_symlink():
            return IntegrityReport((JOURNAL,))
        data = journal_bytes(directory)
    except OSError:
        return IntegrityReport((JOURNAL,))
    return _check(directory, paths, data)


def _check(directory: Path, paths: list[Path], data: bytes) -> IntegrityReport:
    rows, issues, _ = _parse(data)
    files = {path.name: path for path in paths if _safe_name(path.name)}
    if len(files) != len(paths):
        issues.append("invalid session file name")
    retired = _retired(directory)
    named: dict[str, list[dict]] = {}
    pending: list[str] = []
    unhashed = 0
    for number, row in rows:
        if "sha256" not in row:
            if "prev" in row:
                issues.append(f"missing sha256 at row {number}")
            else:
                unhashed += 1
        if "ledger_file" in row:
            name = row["ledger_file"]
            if not _safe_name(name):
                issues.append(f"invalid ledger file at row {number}")
                continue
        elif "prev" in row:
            issues.append(f"missing ledger file at row {number}")
            continue
        else:
            candidates = _legacy_names(row)
            if not candidates:
                continue
            name = next((name for name in candidates if name in files),
                        next((name for name in candidates if name in retired), candidates[0]))
        named.setdefault(name, []).append(row)

    for name in sorted(files.keys() | named.keys()):
        path, history = files.get(name), named.get(name, [])
        if path is None:
            # Absent is an earlier state only before the first row or after
            # retention. Otherwise somebody removed the file.
            earlier = len(history) == 1 or name in retired
            if earlier and pending_committed(directory, name, history[-1]):
                pending.append(name)
            elif name not in retired:
                issues.append(name)
            continue
        latest_row = history[-1] if history else None
        if latest_row is None or path.is_symlink():
            issues.append(name)
        elif "sha256" in latest_row:
            try:
                digest = _text_digest(path)
            except OSError:
                issues.append(name)
                continue
            if latest_row["sha256"] != digest:
                # A pending file excuses only text an earlier row recorded,
                # so it cannot launder an edited .ctx.
                if (any(row.get("sha256") == digest for row in history[:-1])
                        and pending_committed(directory, name, latest_row)):
                    pending.append(name)
                else:
                    issues.append(name)
    return IntegrityReport(tuple(dict.fromkeys(issues)), unhashed, tuple(pending))


def recover_pending(ledger_dir: str) -> None:
    """Settle pending files left by a crash. The checkpoint writer holds the lock.

    A file the journal committed goes into place, unless the .ctx it would
    replace matches no recorded state: then both stay, the edit stays reported
    and readers keep reading the committed text. A file that only repeats the
    .ctx goes the same way. Every other pending file is renamed to a name that
    carries its sha256. Nothing is deleted and the journal is not touched.
    """
    directory = Path(ledger_dir)
    left = sorted(path for path in directory.glob("session-*.ctx" + PENDING_SUFFIX)
                  if path.is_symlink() or path.is_file())
    if not left:
        return
    if (directory / JOURNAL).is_symlink():
        raise ValueError("journal is a symbolic link")
    committed = _check(directory, sorted(directory.glob("session-*.ctx")),
                       journal_bytes(directory)).pending
    in_use = {os.path.basename(path) for path in committed_paths(ledger_dir).values()}
    for path in left:
        target = path.with_name(path.name.removesuffix(PENDING_SUFFIX))
        if target.name in committed or _same_bytes(path, target):
            _replace_file(os.fspath(path), os.fspath(target))
        elif path.name not in in_use:
            set_aside(path)


def settle_views(ledger_dir: str) -> None:
    """Put gists and event rows in place when the journal committed them.

    The others are dropped, not kept aside: both are views the transcript can
    produce again. The checkpoint writer holds the lock, and calls this both
    after its own journal row and before it starts, to finish what a killed
    checkpoint left.
    """
    directory = Path(ledger_dir)
    for path in sorted(directory.glob(f"{SESSION_PREFIX}*{GIST_SUFFIX}{PENDING_SUFFIX}")):
        if not (path.is_symlink() or path.is_file()):
            continue
        stem = path.name[len(SESSION_PREFIX):-len(GIST_SUFFIX + PENDING_SUFFIX)]
        text = pending_gist_text(ledger_dir, stem)
        if not text:
            path.unlink()
            continue
        # latest-gist.md first: until the rename, readers use the pending copy.
        if live_gist_stem(ledger_dir) == stem:
            atomic_write_text(os.fspath(directory / "latest-gist.md"), text)
        _replace_file(os.fspath(path), os.fspath(path).removesuffix(PENDING_SUFFIX))
    events = os.fspath(directory / "events.jsonl")
    if f'"{STAGED}"' in _read_text(events):
        rewrite_text(events, lambda text: settle_events_text(ledger_dir, text))


def set_aside(pending: str | os.PathLike[str]) -> None:
    """Rename a pending file, if there is one, to a name with its sha256."""
    path = Path(pending)
    if os.path.lexists(path):
        target = _aside_path(path, path.name.removesuffix(PENDING_SUFFIX))
        _replace_file(os.fspath(path), os.fspath(target))


def is_leftover_name(name: str) -> bool:
    """True for the name of a pending file or of a file set aside."""
    return bool(_WAITING.match(name) or _ASIDE.match(name))


def leftover_files(ledger_dir: str | os.PathLike[str]) -> list[str]:
    """Names of files a killed checkpoint left that no reader uses.

    These are pending files the journal did not commit, pending files that
    only repeat the file beside them, and files set aside whose name carries
    the sha256 of their bytes. A pending file the journal committed is the
    session's text, so it is not one of them.
    """
    directory = Path(ledger_dir)
    in_use = set(committed_paths(os.fspath(directory)).values())
    found = []
    for path in sorted(item for item in directory.iterdir() if item.is_file()):
        waiting, aside = _WAITING.match(path.name), _ASIDE.match(path.name)
        if waiting:
            name, stem, kind = waiting.groups()
            used = (bool(pending_gist_text(os.fspath(directory), stem))
                    if kind == GIST_SUFFIX else os.fspath(path) in in_use)
            if not used or _same_bytes(path, directory / name):
                found.append(path.name)
        elif aside and _digest(path.read_bytes()) == aside[1]:
            found.append(path.name)
    return found


def _same_bytes(path: Path, target: Path) -> bool:
    """True when renaming ``path`` over ``target`` would lose nothing."""
    return not any(item.is_symlink() or not item.is_file() for item in (path, target)
                   ) and path.read_bytes() == target.read_bytes()


def _aside_path(path: Path, name: str) -> Path:
    data = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
    first = target = path.with_name(name + ASIDE_SUFFIX + _digest(data))
    number = 0
    # The same bytes may share one name. Anything else there is kept.
    while os.path.lexists(target) and not _same_bytes(path, target):
        number += 1
        target = first.with_name(f"{first.name}-{number}")
    return target
