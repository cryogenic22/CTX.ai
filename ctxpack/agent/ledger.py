"""Ledger paths, journal order, and atomic writes.

Leaf module: stdlib plus ``ctxpack.core`` only. ``checkpoint``,
``session_reader``, ``conflict_lint``, and ``brief`` import path, order,
and I/O helpers from here so they do not import each other for those
jobs.

Session filenames used to be ``session-<id[:8]>.ctx``. Two sessions that
share an 8-character prefix (Codex and custom adapters do this) overwrote
each other's ledger. New writes use the full sanitized id, or a
deterministic hash suffix when the id is long. Readers still open an
existing 8-character file when that is the only file for the session.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from typing import Callable, Collection, Iterable, Iterator, Optional

from ..core.errors import IO_ERROR, ParseError, classify_exception, warn
from ..core.model import CTXDocument, KeyValue, Section
from ..core.rank import INVALID_ROWS, load_events
from ..core.serializer import serialize_section

SESSION_PREFIX = "session-"
SESSION_SUFFIX = ".ctx"
GIST_SUFFIX = "-gist.md"
# New ledger text waits beside the .ctx under this suffix until its journal
# row is written. From that row on the pending file is the session's text:
# readers find it through committed_paths, never by globbing "*.ctx".
PENDING_SUFFIX = ".pending"
ASIDE_SUFFIX = ".aside-"  # then the sha256 of the bytes set aside
# Event rows wait inside events.jsonl, beside the session's older rows. This
# extra key holds the ``prev`` of the journal row that will commit them.
STAGED = "journal_prev"
LEGACY_STEM_LEN = 8
# Full sanitized ids are kept through this length (a UUID fits). Longer
# ids take a prefix plus a hash so two long ids cannot share a filename.
MAX_STEM_LEN = 80
_HASH_LEN = 12

_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
_TURN_IN_SRC_RE = re.compile(r"#turn(\d+)\b")

# Section-name prefixes (post "ENTITY-") → the field that carries the fact.
# Longest-first so USER-REQUEST wins over a hypothetical USER.
_KIND_PRIMARY_KEY = (
    ("FAILED-APPROACH", "NOTE"),
    ("USER-REQUEST", "REQUEST"),
    ("CONSTRAINT", "RULE"),
    ("TOOL-BASH", "RAN"),
    ("DECISION", "DECISION"),
    ("RATIONALE", "NOTE"),
    ("LITERAL", "VALUE"),
    ("ERROR", "MESSAGE"),
    ("TASK", "TASK"),
    ("FILE", "PATH"),
)


class UnsafeSessionId(ValueError):
    """Session id is not safe to use as a ledger filename."""


def ledger_stem(session_id: str) -> str:
    """Filesystem stem for ``session_id``.

    Empty becomes ``unknown``. ``/``, ``\\``, NUL, and ``..`` are rejected.
    Other characters outside ``[A-Za-z0-9._-]`` become ``-``. When that
    sanitized form is the raw id and it fits in :data:`MAX_STEM_LEN`, it
    is the stem. When sanitizing changed the id (``a b`` and ``a:b`` both
    become ``a-b``) or the id is longer than the cap, a short SHA-256
    suffix is appended so the two ids cannot share a filename.
    """
    raw = (session_id or "").strip()
    if not raw:
        return "unknown"
    if "\x00" in raw or "/" in raw or "\\" in raw or ".." in raw or raw in {".", ".."}:
        raise UnsafeSessionId(
            f"refusing session id {raw!r}: path separator or '..'")
    sanitized = _UNSAFE_CHARS.sub("-", raw).strip(".-")
    if not sanitized or ".." in sanitized or sanitized in {".", ".."}:
        raise UnsafeSessionId(
            f"refusing session id {raw!r}: empty after sanitizing")
    if sanitized == raw and len(sanitized) <= MAX_STEM_LEN:
        return sanitized
    # An event row can name anything, also half of a surrogate pair.
    digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:_HASH_LEN]
    head = sanitized[: MAX_STEM_LEN - 1 - _HASH_LEN].rstrip(".-")
    if not head:
        head = "s"
    return f"{head}-{digest}"


def legacy_stem(session_id: str) -> str:
    """Historical ``id[:8]`` filename stem, or ``""`` when that slice is unsafe.

    Used only to find a ledger written before collision-free stems.
    Never used as the name of a new file when a longer stem is required.
    """
    raw = (session_id or "").strip()
    stem = raw[:LEGACY_STEM_LEN]
    if (not stem or "/" in stem or "\\" in stem or ".." in stem
            or "\x00" in stem or not re.fullmatch(r"[A-Za-z0-9._-]+", stem)):
        return ""
    return stem


def session_ctx_name(stem: str) -> str:
    return f"{SESSION_PREFIX}{stem}{SESSION_SUFFIX}"


def session_gist_name(stem: str) -> str:
    return f"{SESSION_PREFIX}{stem}{GIST_SUFFIX}"


def ctx_path(ledger_dir: str, stem: str) -> str:
    return os.path.join(ledger_dir, session_ctx_name(stem))


def gist_path(ledger_dir: str, stem: str) -> str:
    return os.path.join(ledger_dir, session_gist_name(stem))


def text_digest(path: str | os.PathLike[str]) -> str:
    """SHA-256 of a ledger file as the journal records it, with LF endings."""
    with open(path, "rb") as handle:
        data = handle.read()
    return hashlib.sha256(
        data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")).hexdigest()


def pending_committed(ledger_dir: str | os.PathLike[str], name: str, row: dict) -> bool:
    """True when ``row``, the latest for ``name``, names the pending file's text.

    Every writer that leaves a pending file also records ``ledger_file``.
    """
    path = os.path.join(ledger_dir, name + PENDING_SUFFIX)
    if row.get("ledger_file") != name or os.path.islink(path) or not os.path.isfile(path):
        return False
    try:
        return row.get("sha256") == text_digest(path)
    except OSError:
        return False


def committed_paths(ledger_dir: str) -> dict[str, str]:
    """``{stem: path of the session's committed text}``, sorted by stem.

    The one answer every reader uses. It is the pending file when the latest
    journal row names that file's sha256, whatever the ``.ctx`` holds, and the
    ``.ctx`` otherwise. Nothing is written. Read the path with
    :func:`read_ledger_text`.
    """
    try:
        names = set(os.listdir(ledger_dir))
    except OSError:
        return {}
    waiting = {name[:-len(PENDING_SUFFIX)] for name in names
               if name.endswith(SESSION_SUFFIX + PENDING_SUFFIX)}
    latest: dict[str, dict] = {}
    if waiting and not os.path.islink(os.path.join(ledger_dir, "checkpoints.jsonl")):
        for row in iter_checkpoint_rows(ledger_dir):
            name = row.get("ledger_file")
            if isinstance(name, str) and name in waiting:
                latest[name] = row
    found: dict[str, str] = {}
    for name in names | latest.keys():
        stem = name[len(SESSION_PREFIX):-len(SESSION_SUFFIX)]
        if not (name.startswith(SESSION_PREFIX) and name.endswith(SESSION_SUFFIX) and stem):
            continue
        path = os.path.join(ledger_dir, name)
        if name in latest and pending_committed(ledger_dir, name, latest[name]):
            found[stem] = path + PENDING_SUFFIX
        # A rename may land while this looks, so ask the disk again.
        elif name in names or os.path.isfile(path):
            found[stem] = path
    return dict(sorted(found.items()))


def committed_path(ledger_dir: str, stem: str) -> str:
    """Path to read for one stem. The file may be absent."""
    return committed_paths(ledger_dir).get(stem) or ctx_path(ledger_dir, stem)


def read_ledger_text(path: str) -> str:
    """Text of a path from :func:`committed_paths`.

    Readers take no lock. When a checkpoint renames the pending file into
    place first, the same text is at the ``.ctx``.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        if not path.endswith(PENDING_SUFFIX):
            raise
    with open(path[:-len(PENDING_SUFFIX)], encoding="utf-8") as handle:
        return handle.read()


def list_session_stems(ledger_dir: str) -> list[str]:
    """Sorted stems of the sessions that have committed text."""
    return list(committed_paths(ledger_dir))


def _trusted_rows(ledger_dir: str) -> list[dict]:
    if os.path.islink(os.path.join(ledger_dir, "checkpoints.jsonl")):
        return []
    return list(iter_checkpoint_rows(ledger_dir))


def _session_of(row: dict) -> str:
    return str(row.get("session") or "")


class _Commits:
    """Which event rows belong to a checkpoint that has a journal row."""

    def __init__(self, journal: Iterable[dict]) -> None:
        self.known: set[tuple[str, str]] = set()
        self.links: set[tuple[str, str, str]] = set()
        self.unhashed: set[str] = set()
        for row in journal:
            session, sha = _session_of(row), row.get("sha256")
            if isinstance(sha, str):
                self.known.add((session, sha[:12]))
                self.links.add((session, sha[:12], str(row.get("prev") or "")))
            else:
                self.unhashed.add(session)

    def has(self, row: dict) -> bool:
        checkpoint, session = row.get("checkpoint"), _session_of(row)
        if STAGED in row:
            return (session, str(checkpoint), str(row[STAGED])) in self.links
        # Hand-written rows name no checkpoint, and a session with journal
        # rows from before they held a sha256 cannot be judged.
        return (not checkpoint or session in self.unhashed
                or (session, str(checkpoint)) in self.known)


def committed_events(ledger_dir: str, own: Optional[dict] = None,
                     diagnostics: Optional[list] = None) -> list[dict]:
    """The events.jsonl rows that count, in file order.

    The one answer every reader uses. A row counts when the journal has a row
    for its session and checkpoint. Staged rows whose checkpoint is committed
    replace the session's older rows. ``own`` is a journal row that is about
    to be written. Nothing is written here. A line that is not a JSON object
    is left out and named on stderr and in ``diagnostics``.
    """
    # Events first: a checkpoint that lands between the two reads can then
    # only add the journal row that the events just read need.
    path = os.path.join(ledger_dir, "events.jsonl")
    bad: list[str] = []
    loaded = load_events(path, bad)
    rows = [row for row in loaded if isinstance(row, dict)]
    count = len(bad) + len(loaded) - len(rows)
    if count:
        worse = sorted(set(bad) - {INVALID_ROWS})
        note = note_skipped(path, worse[0] if worse else INVALID_ROWS, count)
        if diagnostics is not None:
            diagnostics.append(note)
    commits = _Commits(_trusted_rows(ledger_dir) + ([own] if own else []))
    rows = [row for row in rows if commits.has(row)]
    renewed = {_session_of(row) for row in rows if STAGED in row}
    return [{key: value for key, value in row.items() if key != STAGED}
            for row in rows if STAGED in row or _session_of(row) not in renewed]


def settle_events_text(ledger_dir: str, text: str) -> str:
    """``text`` of events.jsonl with every staged row put in place or dropped."""
    commits = _Commits(_trusted_rows(ledger_dir))
    lines = [(raw, event_row(raw)) for raw in text.split("\n") if raw.strip()]
    renewed = {_session_of(row) for _, row in lines if STAGED in row and commits.has(row)}
    out = []
    for raw, row in lines:
        if STAGED in row:
            if not commits.has(row):
                continue
            del row[STAGED]
            raw = json.dumps(row)
        elif row and _session_of(row) in renewed:
            continue
        out.append(raw + "\n")
    return "".join(out)


def uncommitted_rows(ledger_dir: str, lines: Iterable[str]) -> set[str]:
    """The ``lines`` that are staged event rows without their journal row."""
    commits = _Commits(_trusted_rows(ledger_dir))
    return {raw for raw in lines
            if STAGED in (row := event_row(raw)) and not commits.has(row)}


def event_row(raw: str) -> dict:
    """One line of events.jsonl, or ``{}`` when it is not a JSON object.

    A line with bytes that are not UTF-8 is not one, even where the JSON around
    them is whole: which fact it names, or why, would be a guess.
    """
    try:
        raw.encode("utf-8")  # Refuses what _read_text could not decode.
        row = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return row if isinstance(row, dict) else {}


def pending_gist_text(ledger_dir: str, stem: str) -> str:
    """The session's waiting gist when its latest row names it, else ``""``."""
    latest: dict = {}
    for row in _trusted_rows(ledger_dir):
        if row.get("ledger_file") == session_ctx_name(stem):
            latest = row
    path = gist_path(ledger_dir, stem) + PENDING_SUFFIX
    if not latest or os.path.islink(path):
        return ""
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return ""
    # A checkout may have CRLF endings.
    wanted = latest.get("gist_sha256")
    for candidate in (text, text.replace("\r\n", "\n")):
        if hashlib.sha256(candidate.encode("utf-8")).hexdigest() == wanted:
            return candidate
    return ""


def read_session_gist(ledger_dir: str, stem: str) -> str:
    """The session's committed gist, or ``""``. Nothing is written."""
    waiting = pending_gist_text(ledger_dir, stem)
    if waiting:
        return waiting
    try:
        with open(gist_path(ledger_dir, stem), encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def live_gist_stem(ledger_dir: str) -> str:
    """Stem whose waiting gist is the text for latest-gist.md, or ``""``.

    That is the session of the last live journal row, unless an archive row
    (backfill) is newer for the same file: a gist from an archive checkpoint
    never becomes the latest one.
    """
    archived: set[str] = set()
    for row in reversed(_trusted_rows(ledger_dir)):
        stem = _ledger_file_stem(row)
        if not row.get("archive"):
            return "" if stem in archived else stem
        archived.add(stem)
    return ""


def _ledger_file_stem(row: dict) -> str:
    """Stem of the session file a journal row names, or ``""``."""
    name = row.get("ledger_file")
    if not (isinstance(name, str) and name.startswith(SESSION_PREFIX)
            and name.endswith(SESSION_SUFFIX) and name == os.path.basename(name)):
        return ""
    return name[len(SESSION_PREFIX):-len(SESSION_SUFFIX)]


def _legacy_unambiguous(known: set[str], legacy: str) -> bool:
    """True when no longer stem shares ``legacy`` as a prefix."""
    return not any(
        stem != legacy and stem.startswith(legacy) for stem in known)


def legacy_owned_by(ledger_dir: str, session_id: str, legacy: str) -> bool:
    """True when the 8-character file may belong to ``session_id``.

    No journal row with that prefix, or the only such row is this
    session. A newer id that merely shares the prefix does not.
    """
    if not legacy or not session_id:
        return False
    owners = {
        full for full in iter_journal_session_ids(ledger_dir)
        if legacy_stem(full) == legacy
    }
    if not owners:
        return True
    return owners == {session_id}


def iter_checkpoint_rows(ledger_dir: str,
                         damaged: Optional[list[int]] = None) -> Iterator[dict]:
    """Yield readable checkpoint objects, skipping damaged lines.

    ``damaged`` gets, for each skipped line, the number of rows before it.
    """
    count = 0
    try:
        with open(os.path.join(ledger_dir, "checkpoints.jsonl"), "rb") as handle:
            for line in handle:
                try:
                    row = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    row = None
                if isinstance(row, dict):
                    count += 1
                    yield row
                elif damaged is not None and line.strip():
                    damaged.append(count)
    except OSError:
        return


def iter_journal_session_ids(ledger_dir: str) -> list[str]:
    """Full session ids in first-checkpoint order. Bad lines are skipped."""
    order: list[str] = []
    seen: set[str] = set()
    for row in iter_checkpoint_rows(ledger_dir):
        sid = str(row.get("session", "") or "")
        if sid and sid not in seen:
            seen.add(sid)
            order.append(sid)
    return order


def last_live_session_id(ledger_dir: str) -> str:
    """Full id of the last non-archive journal row, else the last row."""
    sid = ""
    sid_any = ""
    for row in iter_checkpoint_rows(ledger_dir):
        sid_any = str(row.get("session", "") or "")
        if not row.get("archive"):
            sid = sid_any
    return sid or sid_any


def _has_text(ledger_dir: str, stem: str, known: Collection[str]) -> bool:
    return stem in known or os.path.isfile(ctx_path(ledger_dir, stem))


def stem_on_disk(ledger_dir: str, session_id: str,
                 known: Optional[Collection[str]] = None) -> str:
    """Stem of the ctx file for ``session_id``.

    Prefer the collision-free file when it exists. Otherwise the legacy
    8-character file, and only when this session owns that prefix.
    Otherwise the collision-free stem (the name a new write would use).
    ``known`` is :func:`list_session_stems`, for a caller that loops.
    """
    if known is None:
        known = list_session_stems(ledger_dir)
    try:
        stem = ledger_stem(session_id)
    except UnsafeSessionId:
        stem = ""
    if stem and _has_text(ledger_dir, stem, known):
        return stem
    legacy = legacy_stem(session_id)
    if (legacy and legacy != stem
            and _has_text(ledger_dir, legacy, known)
            and _legacy_unambiguous(set(known), legacy)
            and legacy_owned_by(ledger_dir, session_id, legacy)):
        return legacy
    return stem or "unknown"


def write_stem(ledger_dir: str, session_id: str) -> str:
    """Stem to write for ``session_id``.

    A fresh session gets :func:`ledger_stem`. Re-checkpoint of a session
    that already has only the legacy 8-character file updates that file
    in place, so the old ledger is not forked into a second copy. A
    legacy file shared with another session is left alone.
    """
    stem = ledger_stem(session_id)
    known = set(list_session_stems(ledger_dir))
    if _has_text(ledger_dir, stem, known):
        return stem
    legacy = legacy_stem(session_id)
    if not legacy or legacy == stem:
        return stem
    if not _has_text(ledger_dir, legacy, known):
        return stem
    if not _legacy_unambiguous(known, legacy):
        return stem
    if not legacy_owned_by(ledger_dir, session_id, legacy):
        return stem
    return legacy


def existing_ctx_path(ledger_dir: str, session_id: str,
                      paths: Optional[dict[str, str]] = None) -> str:
    """Path of the session's committed text when there is any, else ``""``.

    ``paths`` is :func:`committed_paths`, for a caller that loops.
    """
    if paths is None:
        paths = committed_paths(ledger_dir)
    try:
        stem = stem_on_disk(ledger_dir, session_id, paths)
    except UnsafeSessionId:
        return ""
    path = paths.get(stem) or ctx_path(ledger_dir, stem)
    return path if os.path.isfile(path) else ""


def resolve_explicit(ledger_dir: str, session_id: str,
                     known: Optional[dict[str, str]] = None) -> tuple[str, str]:
    """``(stem, path)`` for an explicit session id. The file may be absent.
    ``known`` is :func:`committed_paths`, for a caller that loops."""
    if known is None:
        known = committed_paths(ledger_dir)
    try:
        stem = ledger_stem(session_id)
    except UnsafeSessionId:
        stem = ""
    if stem and stem in known:
        return stem, known[stem]
    legacy = legacy_stem(session_id)
    if (legacy and legacy in known
            and _legacy_unambiguous(set(known), legacy)
            and legacy_owned_by(ledger_dir, session_id, legacy)):
        return legacy, known[legacy]
    if session_id:
        matches = sorted(
            s for s in known
            if s == session_id or s.startswith(session_id))
        if len(matches) == 1:
            return matches[0], known[matches[0]]
    if stem:
        return stem, ctx_path(ledger_dir, stem)
    return "", ""


def matching_stems(stems: list[str], needle: str) -> list[str]:
    """Stems named by ``needle``: exact match, else a unique prefix.

    An ambiguous prefix matches nothing, so one 8-character query cannot
    hide two sessions that share it.
    """
    if not needle:
        return []
    exact = [stem for stem in stems if stem == needle]
    if exact:
        return exact
    prefixed = [
        stem for stem in stems
        if stem.startswith(needle) or needle.startswith(stem)
    ]
    if len(prefixed) == 1:
        return prefixed
    return []


def journal_session_order(ledger_dir: str) -> list[str]:
    """On-disk stems in first-checkpoint order.

    The journal stores the full session id. Each id is mapped to the
    file that actually exists (collision-free stem, else legacy 8-char).
    """
    order: list[str] = []
    seen: set[str] = set()
    known = list_session_stems(ledger_dir)
    for full in iter_journal_session_ids(ledger_dir):
        stem = stem_on_disk(ledger_dir, full, known)
        if stem and stem not in seen:
            seen.add(stem)
            order.append(stem)
    return order


def recency_session_order(ledger_dir: str) -> list[str]:
    """On-disk stems, oldest first, by each session's last live journal row.

    For the brief, where the session that spoke last is the newest. Archive
    (backfill) rows do not count, so a session that has no other row is older
    than every live one. Ties keep :func:`journal_session_order`, which the
    lint and the committed files use and which this does not change.
    """
    last: dict[str, int] = {}
    for index, row in enumerate(iter_checkpoint_rows(ledger_dir)):
        if not row.get("archive"):
            last[_session_of(row)] = index
    known = list_session_stems(ledger_dir)
    rank: dict[str, int] = {}
    for full, index in last.items():
        stem = stem_on_disk(ledger_dir, full, known)
        rank[stem] = max(index, rank.get(stem, -1))
    return sorted(journal_session_order(ledger_dir),
                  key=lambda stem: rank.get(stem, -1))


def atomic_write_text(path: str, text: str) -> None:
    """Write ``text`` via a temp file in the same directory, then replace.

    ``newline="\\n"`` so the bytes do not depend on the platform. A crash
    before :func:`os.replace` leaves the previous file intact. The replace
    holds the ledger lock.
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    from .filelock import ledger_lock
    with ledger_lock(directory):
        _replace_text(path, text)


def rewrite_text(path: str, transform: Callable[[str], str]) -> None:
    """Replace ``path`` with ``transform(current)`` under the ledger lock.

    ``current`` is the file text, or ``""`` when the file is missing.
    The read and the replace are one critical section. ``events.jsonl``
    uses this so two checkpoints cannot drop each other's rows. Bytes that
    are not UTF-8 come back as they were (see :func:`_read_text`).
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    from .filelock import ledger_lock
    with ledger_lock(directory):
        _replace_text(path, transform(_read_text(path)), errors="surrogateescape")


def append_text(path: str, text: str, *, preserve_lf: bool = False) -> None:
    """Append UTF-8 ``text`` under the ledger lock.

    With ``preserve_lf``, bypass Windows CRT newline translation.
    The default preserves the historical append behavior.
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    from .filelock import ledger_lock
    with ledger_lock(directory):
        append_unlocked(path, text, preserve_lf=preserve_lf)


def append_unlocked(path: str, text: str, *, preserve_lf: bool = False) -> None:
    """:func:`append_text` for a caller that holds the lock, or that must
    report it could not get it. Only for a file nothing rewrites."""
    data = text.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if preserve_lf:
        flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o644)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_text(path: str) -> str:
    """Text for a rewrite. Bytes that are not UTF-8 survive the round trip."""
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8", errors="surrogateescape",
              newline="\n") as handle:
        return handle.read()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("failed to append ledger file")
        view = view[written:]


def _replace_text(path: str, text: str, errors: str = "strict") -> None:
    """Replace ``path`` without taking the lock. Callers hold it."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ctxpack-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors=errors,
                       newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_file(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _replace_file(tmp: str, path: str) -> None:
    """Rename ``tmp`` onto ``path``.

    Windows denies the replace while another process is replacing the
    same file. The bytes in ``tmp`` stay put, so a short retry still
    publishes that snapshot. The ledger lock is what keeps two
    snapshots from dropping each other's rows.
    """
    for attempt in range(40):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.01)


def sync_directory(path: str) -> None:
    """Ask for renames inside ``path`` to survive a power cut, best effort.

    Windows cannot fsync a directory and some filesystems refuse it. That
    must not stop a checkpoint: file contents have their own fsync, and
    safety after a killed process does not depend on this one.
    """
    if sys.platform == "win32":
        return
    try:
        fd = os.open(path or ".", os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        return


def note_corrupt_ledger(path: str, exc: BaseException) -> dict[str, str]:
    """Record one unreadable ledger. The message names the basename only.

    ``ParseError`` is reported as ``parse_error``. Every other exception
    goes through :func:`classify_exception`, so a caller-minted class name
    cannot reach stderr.
    """
    if isinstance(exc, ParseError):
        reason = "parse_error"
    else:
        reason = classify_exception(exc)
    name = os.path.basename(path) or path
    warn(f"ctxpack: corrupt ledger {name} ({reason}) — skipped; "
         f"other sessions remain readable")
    return {"kind": "corrupt_ledger", "path": name, "reason": reason}


def note_skipped(path: str, reason: str, rows: int = 0) -> dict[str, object]:
    """Record rows, or a whole optional file, that a reader left out.

    ``rows`` is 0 for the whole file. Names the basename only.
    """
    name = os.path.basename(path) or path
    what = f"{rows} row{'s' if rows != 1 else ''} of {name}" if rows else name
    warn(f"ctxpack: skipped {what} ({reason}); the rest of the ledger "
         f"remains readable")
    return {"kind": "skipped", "path": name, "reason": reason, "rows": rows}


def is_unreadable(note: dict) -> bool:
    """Whether a check must refuse what ``note`` says a reader skipped.

    Bytes that cannot be decoded, or a value the JSON reader gives up on. A
    torn or odd row was always passed over, by checks too.
    """
    return (note["kind"] == "skipped"
            and note["reason"] not in (INVALID_ROWS, IO_ERROR))


def read_session_document(path: str) -> tuple[Optional[CTXDocument], Optional[dict]]:
    """Parse one session ledger. A bad file yields ``(None, diagnostic)``."""
    from ..core.parser import parse

    try:
        text = read_ledger_text(path)
        return parse(text, level=2, filename=os.path.basename(path)), None
    except Exception as exc:  # noqa: BLE001 — recorded, not swallowed
        return None, note_corrupt_ledger(path, exc)


# ── Section accessors (shared by brief, checkpoint, lint, session_reader) ──


def _kind_of(section: Section) -> str:
    name = section.name.upper()
    if name.startswith("ENTITY-"):
        name = name[len("ENTITY-"):]
    for prefix, _ in _KIND_PRIMARY_KEY:
        if name.startswith(prefix):
            return prefix
    return name.split("-")[0] if "-" in name else name


def _kv(section: Section, key: str) -> str:
    for child in section.children:
        if isinstance(child, KeyValue) and child.key.upper() == key.upper():
            return child.value
    return ""


def _primary_value(section: Section) -> str:
    kind = _kind_of(section)
    for prefix, primary in _KIND_PRIMARY_KEY:
        if kind == prefix:
            value = _kv(section, primary)
            if value:
                return value
    for child in section.children:
        if isinstance(child, KeyValue) and child.key.upper() not in (
                "TURN", "SRC"):
            return child.value
    return ""


def _turn_of(section: Section) -> int:
    turn = _kv(section, "TURN")
    if turn:
        try:
            return int(turn)
        except ValueError:
            pass
    match = _TURN_IN_SRC_RE.search("\n".join(serialize_section(section)))
    return int(match.group(1)) if match else -1


def _sections(doc: CTXDocument) -> list[Section]:
    return [elem for elem in doc.body if isinstance(elem, Section)]
