"""Whether a withdrawal was said before or after a statement of its fact.

The rule is in docs/verify-ci.md, "Retracted decisions". Inside one session
the turn decides. Across sessions the recorded message times decide. The
journal holds them: ``said_times`` dates the last marked statement of each
decision, constraint and failed approach, and with ``retirements`` the
withdrawals. A session last checkpointed before the withdrawal said everything
before it. Where a row has no time, as those of older versions, a withdrawal
comes last when its session was first checkpointed after the checkpoint that
packed the statement, and no journal row before that is damaged. Any other
order is not known. The ``ts`` of a row never proves that a withdrawal came
last: without a clock it may be the time of the first message.

A session whose file is gone, or cannot be read, is judged by what outlasts the
file: the times in the journal, and events.jsonl for what it stated and
withdrew. While a journal row is damaged, that may not be all, so no order with
such a session is proven. Text that is not what the last readable row of its
session names is not dated by the journal. The order of checkpoints still
counts there, but never against the recorded times.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import (
    Any, Container, Iterable, Mapping, NamedTuple, Optional, Sequence)

from ..core.factid import fact_id
from .fact_rename import Now, fold_renames

Said = Mapping[Any, "tuple[int, str]"]  # turn and timestamp


class Copy(NamedTuple):
    """Where a fact was stated. ``mentioned`` is the last turn that repeats
    it in any form, a quote included. ``until`` is the last turn at which it
    may have been stated, where that is not known."""

    session: str
    turn: int
    mentioned: int = 0
    until: int = 0


def retraction_id(target: str) -> str:
    """The fact id of a ``Retracted:`` line, which has no other name."""
    return fact_id("RETRACT", target)


def _key(item: Mapping[str, Any], target: str) -> Any:
    """Whose turn and time a journal item holds, as in ``said_times``."""
    fid = str(item.get(target))
    return (fid, str(item["by"])) if "by" in item else fid


def _items(row: Mapping[str, Any], name: str) -> list[dict]:
    items = row.get(name)
    return [item for item in items if isinstance(item, dict)
            ] if isinstance(items, list) else []


def said_times(said: Said, withdrew: Said, *, stated: Container[str],
               retirements: Iterable[Mapping[str, Any]],
               rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The ``said_times`` of a journal row: the last marked statement of each
    fact of ``stated``, and each withdrawal that ``retirements`` does not hold.
    What ``rows``, the earlier ones of the session, say already is left out.
    ``ts`` is empty where the message has no time."""
    from .conflict_lint import _when

    known = {_key(item, "fact_id"): (item.get("turn"), item.get("ts"))
             for row in rows for item in _items(row, "said_times")}
    held = {(item["target"], item["by"], item["turn"]) for item in retirements}
    items: list[dict[str, Any]] = [
        *({"fact_id": fid, "turn": said[fid][0], "ts": said[fid][1]}
          for fid in sorted(said) if fid in stated),
        *({"fact_id": target, "by": by, "turn": turn, "ts": ts}
          for (target, by), (turn, ts) in sorted(withdrew.items())
          if (target, by, turn) not in held)]
    for item in items:
        item["ts"] = item["ts"] if _when(item["ts"]) else ""
    return [item for item in items
            if known.get(_key(item, "fact_id")) != (item["turn"], item["ts"])]


@dataclass
class _Times:
    """What the journal records of one session: turn and time of statements and
    withdrawals, a time that some turns do not precede, and when everything in
    it had been said. Only a clock proves that: any other ``ts`` is the time of
    the last message, of the first one, or a date.
    ``lost`` when that may not be all and there is no text. ``edited`` when the
    text is not the one its last readable row names."""

    said: dict[Any, tuple[int, Optional[datetime]]] = field(default_factory=dict)
    since: dict[int, Optional[datetime]] = field(default_factory=dict)
    end: Optional[datetime] = None
    lost: bool = False
    edited: bool = False


class FactOrder:
    """The order that one ledger records. An empty one knows only turns."""

    def __init__(self, ledger_dir: str = "", *, read: Container[str] = (),
                 session: str = "", said: Optional[Said] = None,
                 withdrew: Optional[Said] = None,
                 renamed: Sequence[Mapping[str, Any]] = ()) -> None:
        """``read`` are the sessions whose text is in use. ``session`` is
        being checkpointed and is not in the journal yet: a first checkpoint
        comes after every session there. ``renamed`` is what its journal row
        will say under that name."""
        from .conflict_lint import _when
        from .ledger import (
            committed_paths, iter_checkpoint_rows, journal_session_order)

        self._times: dict[str, _Times] = {}
        self._rows: dict[str, list[tuple[int, dict]]] = {}
        self._stems: dict[str, str] = {}
        self._known: dict[str, str] = {}
        self._paths: dict[str, str] = {}
        self._dir = ledger_dir
        self._damaged: list[int] = []
        self._session = session
        self._new_names = renamed
        self._now: Optional[dict[str, dict[str, Now]]] = None
        order = journal_session_order(ledger_dir) if ledger_dir else []
        if session and session not in order:
            order.append(session)
        self.place = {stem: index for index, stem in enumerate(order)}
        if not ledger_dir:
            return
        self._known = committed_paths(ledger_dir)
        self._paths = {stem: path for stem, path in self._known.items()
                       if stem in read}
        for index, row in enumerate(iter_checkpoint_rows(ledger_dir, self._damaged)):
            self._rows.setdefault(self.stem(row), []).append((index, row))
        if session:
            self._times[session] = _Times({
                key: (turn, _when(ts)) for key, (turn, ts) in {
                    **(said or {}), **(withdrew or {})}.items()})

    def stem(self, row: Mapping[str, Any]) -> str:
        """The file name part of the session that a row names. An event row
        written by hand may have only the start of an id."""
        from .ledger import resolve_explicit, stem_on_disk

        sid = str(row.get("session") or "")
        if sid not in self._stems:
            stem = stem_on_disk(self._dir, sid, self._known)
            self._stems[sid] = (stem if stem in self.place
                                else resolve_explicit(self._dir, sid, self._known)[0])
        return self._stems[sid]

    def _of(self, session: str) -> _Times:
        """Read once, and only for a session whose order is asked for."""
        from .conflict_lint import _as_recorded, _when

        if session not in self._times:
            times = self._times[session] = _Times()
            rows = [row for _index, row in self._rows.get(session, [])]
            path = self._paths.get(session, "")
            times.lost = not path and bool(self._damaged)
            if times.lost or not rows:
                return times
            times.edited = bool(path) and not _as_recorded(
                os.fspath(path), rows[-1].get("sha256"))
            # latency_ms is written only beside a clock time.
            times.since = {row["turns"] - 1: _when(row.get("ts")) for row in rows
                           if isinstance(row.get("turns"), int)
                           and "latency_ms" not in row}
            if "latency_ms" in rows[-1]:
                times.end = _when(rows[-1].get("ts"))
            for row in rows:
                for item in _items(row, "said_times"):
                    if isinstance(item.get("turn"), int):
                        times.said[_key(item, "fact_id")] = (
                            item["turn"], _when(item.get("ts")))
            for item in _items(rows[-1], "retirements"):
                key, turn = _key(item, "target"), item.get("turn")
                if isinstance(turn, int) and turn >= times.said.get(key, (0,))[0]:
                    times.said[key] = (turn, _when(item.get("ts")))
        return self._times[session]

    def withdrew(self, session: str, target: str, by: str) -> Optional[int]:
        """The last turn at which the journal says that ``session`` withdrew
        ``target``, as in ``last``. None where it does not say so."""
        return self._of(session).said.get((target, by or retraction_id(target)), (None,))[0]

    def recorded(self, session: str) -> bool:
        """Is the text of ``session`` in use, and what its last row names?"""
        return not self.lost_text(session) and not self._of(session).edited

    def names(self, session: str) -> dict[str, Now]:
        """What the journal says that the old ids of one session are now."""
        return fold_renames(item for _index, row in self._rows.get(session, ())
                            for item in _items(row, "renamed"))

    def outlasting(self, session: str, kinds: Container[str]) -> dict[str, int]:
        """The facts that ``session`` stated, each with a turn, by what
        outlasts its file: its event rows, and the times in the journal where
        an event row is lost. Not the old ids that the journal explains."""
        names = self.names(session)
        rows = [
            *(item for _index, row in self._rows.get(session, ())
              for item in _items(row, "said_times")
              if "by" not in item and item.get("fact_id") not in names),
            *(row for row in self.events()
              if row["session"] == session and row.get("event") == "fact_asserted"
              and isinstance(row.get("detail"), dict)
              and str(row["detail"].get("kind")) in kinds)]
        return {str(row.get("fact_id")): row["turn"] for row in rows
                if isinstance(row.get("turn"), int)}

    def renamed(self, target: str) -> tuple[
            dict[str, set[str]], Optional[tuple[str, ...]]]:
        """What the statements that had the id ``target`` are called now: each
        new id with the sessions where it took the place of ``target``. Every
        reader that looks up an id which a line names goes through here.

        The second value is None, unless some session could not tell: then it
        is the ids that may be meant there. A session whose text is not the one
        its last row names, or whose last row may be lost, cannot tell either:
        its journal rows prove nothing about a text."""
        if self._now is None:
            self._now = {stem: names for stem in self._rows
                         if (names := self.names(stem))}
            if self._new_names:
                self._now[self._session] = fold_renames([
                    *(item for _index, row in self._rows.get(self._session, ())
                      for item in _items(row, "renamed")), *self._new_names])
        found: dict[str, set[str]] = {}
        unsure: Optional[set[str]] = None
        for stem, names in self._now.items():
            if target not in names:
                continue
            sure, ids = names[target]
            times = self._of(stem)
            if sure and not times.edited and not times.lost:
                found.setdefault(ids[0], set()).add(stem)
            else:
                unsure = {*(unsure or ()), *ids}
        return found, None if unsure is None else tuple(sorted(unsure))

    def events(self) -> list[dict]:
        """The rows of events.jsonl that count, each with the file name part of
        its session. Not those of the session being checkpointed, which are old."""
        from ..core.rank import load_events
        from .ledger import committed_events

        if not self._dir:
            return []
        rows = [{**row, "session": self.stem(row)}
                for row in committed_events(self._dir)]
        if self._damaged:
            # The damaged journal row may be the one that committed a row of a
            # session whose file is gone.
            loaded = load_events(os.path.join(self._dir, "events.jsonl"), [])
            rows = [row for row in rows if row["session"] in self._paths] + [
                row for row in ({**row, "session": self.stem(row)}
                                for row in loaded if isinstance(row, dict))
                if row["session"] not in self._paths]
        return [row for row in rows if row["session"] != self._session]

    def copy(self, session: str, fid: str, turn: int) -> Optional[Copy]:
        """The last statement of a fact that an event row says ``session``
        first stated at ``turn``. None where the text of the session is in use
        and says it better."""
        if not self.lost_text(session):
            return None
        times = self._of(session)
        if fid in times.said:
            return Copy(session, times.said[fid][0])
        # An older version did not record whether the fact was repeated.
        last = self._last_turn(session, turn)
        return Copy(session, turn, last, last)

    def lost_text(self, session: str) -> bool:
        """Is what outlasts the session file all there is of ``session``?"""
        return session not in self._paths

    def _last_turn(self, session: str, turn: int) -> int:
        return max((row["turns"] - 1 for _index, row in self._rows.get(session, ())
                    if isinstance(row.get("turns"), int)), default=turn)

    def overrides(self, session: str, target: str, by: str, turn: int,
                  mentions: Iterable[int] = (), known: int = 0) -> tuple[int, int]:
        """The turns between which ``session`` last said that ``by`` supersedes
        ``target``, by a row that does not give the turn of that line.

        That is ``turn``, the row's own, when the journal dates the statement
        ``by``: this version then wrote the row. An older version wrote no turn
        for a line that came with a repeat of ``by``, one of ``mentions``. Such
        a line needs the id of ``target``, which no session held before the
        turn ``known``. The journal may date one such line, not a later one."""
        times = self._of(session)
        if not self._dir or by in times.said:
            return turn, turn
        turns = sorted({turn, *mentions})
        if self.lost_text(session):
            turns.append(self._last_turn(session, turn))
        first = turn if self._damaged else next(
            (at for at in turns if at >= known), turn)
        first = max(first, times.said.get((target, by), (turn,))[0])
        return first, max(first, turns[-1])

    def _came_first(self, copy: Copy, session: str) -> bool:
        """Was ``copy`` packed before the first checkpoint of ``session``? A
        damaged row before that may be an earlier one, or may have held the
        time of a statement or a withdrawal."""
        ours = self._rows.get(session)
        if not ours and session != self._session:
            return False
        first = ours[0][0] if ours else sum(map(len, self._rows.values()))
        turn = max(copy.turn, copy.mentioned)
        return any(index < first and isinstance(row.get("turns"), int)
                   and row["turns"] > turn
                   for index, row in self._rows.get(copy.session, ())
                   ) and not any(index <= first for index in self._damaged)

    def last(self, target: str, by: str, at: tuple[str, int, int],
             copy: Copy, named: str = "") -> Optional[bool]:
        """Was ``target`` withdrawn at ``at`` after ``copy`` was stated?

        ``at`` is the session, the turn, and the last turn it may have been.
        ``by`` superseded it, or is "" for a retraction. ``named`` is the older
        id of ``target`` that the line gives, if it does: it speaks only of the
        copies that had this id. None where the ledger does not prove an order.
        In one message the withdrawal counts as later."""
        ours, theirs = self._of(at[0]), self._of(copy.session)
        if ours.lost or theirs.lost:
            return None
        if named and copy.session not in self.renamed(named)[0].get(target, ()):
            return None
        # An event row, all that is left of a deleted file, has the first turn.
        turn, gone = ours.said.get(
            (named or target, by or retraction_id(named or target)), (-1, None))
        if at[0] == copy.session:
            if max(at[1], turn) >= max(copy.turn, copy.until):
                return True
            # Nothing says which was the last one.
            return None if max(at[2], turn) >= copy.turn else False
        if turn < at[1]:
            gone = None
        turn, said = theirs.said.get(target, (copy.turn, None))
        # A damaged row may have held the time of a later statement.
        if turn < copy.turn or (self._damaged and turn < copy.mentioned):
            said = None
        since = said or theirs.since.get(copy.turn)
        edited = ours.edited or theirs.edited
        if gone and since and gone < since:
            return None if edited or at[1] < at[2] else False
        if not edited:
            if gone and ((said and said < gone)
                         or (theirs.end and theirs.end < gone)):
                return True
            if said and ours.end and ours.end < said:
                return False
        return True if self._came_first(copy, at[0]) else None
