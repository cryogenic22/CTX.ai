"""Whether the ledger accounts for a withdrawal that events.jsonl holds.

A ``fact_superseded`` or ``fact_retracted`` row retires a fact in every reader,
and nothing hashes that file. But a checkpoint writes such a row from the same
parse as the session file, whose hash is in the journal. So each honest row has
a twin: a ``Supersedes:`` or ``Retracted:`` entry of the same session, with the
same target and the same replacement, at the row's turn or a later one. That
holds for every version that wrote either kind of row, which is why the check
needs no new field and works on old ledgers.

Where the session file is gone, cannot be read or is not the one that the
journal names, the times in the journal say what the session withdrew. Versions
before 1.5.0 did not record them, so then the row can be neither proven nor
denied. The caller is told which of the two it is.

Such a session also states its facts only in events.jsonl. A statement lost
there can make an older withdrawal count again. Only a checkpoint of the session
changes its rows, and that adds a row to the journal.
"""

from __future__ import annotations

import os
from collections import Counter
from typing import Any, Iterable, Mapping, NamedTuple

from .checkpoint import _file_records
from .fact_order import FactOrder
from .ledger import _session_of, committed_events, committed_paths, iter_checkpoint_rows
from .live_set import _as_int, event_records


class Withdrawal(NamedTuple):
    """One event row that retires ``target``. ``by`` is "" for a retraction."""

    session: str  # as the row names it
    target: str
    by: str
    turn: int


def event_withdrawals(ledger_dir: str | os.PathLike[str]) -> set[Withdrawal]:
    """The withdrawals in the rows of events.jsonl that readers count.

    Fact ids are ASCII, so a row with any other target retires nothing.
    """
    found = set()
    for record in event_records(committed_events(os.fspath(ledger_dir))):
        target = record.get("supersedes") or record["retracts"]
        if target.isascii():
            found.add(Withdrawal(
                record["session"], target, record.get("fact_id", ""), record["turn"]))
    return found


def _last_turns(records: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], int]:
    """``(target, by)`` of each withdrawal in a session file, with the last turn
    that the file gives for it."""
    last: dict[tuple[str, str], int] = {}
    for row in records:
        turn = _as_int(row.get("turn"))
        by = "" if row.get("retracts") else str(row.get("fact_id") or "")
        for target, at in (
                (row.get("supersedes") or row.get("retracts"), row.get("retired_at")),
                *((more[0], more[2]) for more in row.get("more") or ())):
            if target:
                last[str(target), by] = max(turn, _as_int(at))
    return last


def unproven_withdrawals(
    ledger_dir: str | os.PathLike[str], rows: Iterable[Withdrawal],
) -> list[tuple[Withdrawal, bool]]:
    """The ``rows`` that their session does not account for.

    The flag is True when the text that the journal names for the session does
    not say it, and False when there is no such text to ask. A later turn than
    the session gives is not accounted for: it would retire a fact that was
    stated again.
    """
    out = os.fspath(ledger_dir)
    paths = committed_paths(out)
    order = FactOrder(out, read=paths)
    texts: dict[str, dict[tuple[str, str], int]] = {}
    denies: dict[str, bool] = {}
    found = []
    for row in rows:
        stem = order.stem({"session": row.session})
        if stem not in texts:
            records = _file_records(paths[stem], stem) if stem in paths else []
            texts[stem] = _last_turns(records)
            denies[stem] = bool(records) and order.recorded(stem)
        turn = texts[stem].get((row.target, row.by))
        if turn is None and not denies[stem]:
            turn = order.withdrew(stem, row.target, row.by)
        if turn is None or turn < row.turn:
            found.append((row, denies[stem]))
    return found


def _statements(ledger_dir: str) -> set[tuple[str, ...]]:
    """Session, fact id, and what decides how readers use the statement."""
    found = set()
    for row in committed_events(ledger_dir):
        detail = row.get("detail")
        if row.get("event") == "fact_asserted" and isinstance(detail, dict):
            found.add((_session_of(row), *(str(value) for value in (
                row.get("fact_id"), row.get("turn"), detail.get("kind"), detail.get("basis")))))
    return found


def lost_statements(
    earlier: str | os.PathLike[str], ledger_dir: str | os.PathLike[str],
) -> dict[str, int]:
    """How many statements of ``earlier`` each session lost without a checkpoint.

    Only sessions without a file: where there is one, readers use that.
    """
    old, new = os.fspath(earlier), os.fspath(ledger_dir)
    lost = Counter(row[0] for row in _statements(old) - _statements(new))
    if not lost:
        return {}
    before, after = (Counter(map(_session_of, iter_checkpoint_rows(path))) for path in (old, new))
    paths = committed_paths(new)
    order = FactOrder(new)
    return {session: count for session, count in lost.items()
            if after[session] <= before[session]
            and order.stem({"session": session}) not in paths}
