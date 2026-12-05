"""Verify checkpoint journal links and the session files they name."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, NoReturn

from .ledger import UnsafeSessionId, ledger_stem, legacy_stem, session_ctx_name

JOURNAL = "checkpoints.jsonl"
_ZERO = "0" * 64
_LF = b"\n"
_SESSION_FILE = re.compile(r"session-[A-Za-z0-9._-]+\.ctx\Z")


@dataclass(frozen=True)
class IntegrityReport:
    issues: tuple[str, ...] = ()
    unhashed: int = 0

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
            deleted.update(item for item in row["deleted"] if _safe_name(item))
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
    """Read the ledger and validate the chain and the latest named file hashes."""
    directory = Path(ledger_dir)
    try:
        paths = sorted(directory.glob("session-*.ctx"))
        if (directory / JOURNAL).is_symlink():
            return IntegrityReport((JOURNAL,))
        data = journal_bytes(directory)
    except OSError:
        return IntegrityReport((JOURNAL,))
    rows, issues, _ = _parse(data)
    files = {path.name: path for path in paths if _safe_name(path.name)}
    if len(files) != len(paths):
        issues.append("invalid session file name")
    retired = _retired(directory)
    latest: dict[str, dict] = {}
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
        latest[name] = row

    for name in sorted(files.keys() | latest.keys()):
        path, latest_row = files.get(name), latest.get(name)
        if path is None:
            if name not in retired:
                issues.append(name)
        elif latest_row is None or path.is_symlink():
            issues.append(name)
        elif "sha256" in latest_row:
            try:
                digest = _digest(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
            except OSError:
                issues.append(name)
                continue
            if latest_row["sha256"] != digest:
                issues.append(name)
    return IntegrityReport(tuple(dict.fromkeys(issues)), unhashed)
