"""Startup-injection telemetry — did the PUSH path actually deliver?

Two field reports (setu 2026-07-21, OntoWiz 2026-07-25) independently
found that the query tools go uncalled while the SessionStart injection
is the surface those agents report benefiting from. Everything we
measure, though, is downstream of a checkpoint: the checkpoint journal proves
what was WRITTEN, and nothing proved what was READ BACK IN. A hook that
silently emitted an empty gist for a month would look identical to a
healthy one.

This log closes that hole. One append-only row per SessionStart, giving
attempted / injected / empty / failed, plus the size and hash of the
bytes actually handed to the agent.

**What this measures, exactly: bytes successfully written to the
SessionStart hook's stdout.** Not that the harness forwarded them, not
that they entered the model's context, not that the model read them,
and certainly not that they helped. Those are three further steps, all
unmeasured. The name for the quantity is ``emitted_to_hook_stdout``,
and every caller should use it rather than "delivered" — see
``ctxpack.core.states.Delivery``, where the non-inference rule is
executable rather than commented.

The receipt is therefore written AFTER the emission it attests to. An
earlier version recorded first, so a failed stdout flush would have been
banked as a successful emission: a receipt that can be true while the
thing it certifies did not happen is worse than no receipt.

Deliberately a separate file from ``events.jsonl``: that one is derived
at checkpoint from a transcript fold ONLY, so it stays byte-replayable
(spec v1.1 §6). Injection is a live event with no transcript record —
folding it in would make the event log unreproducible.

Every write is fail-open. Telemetry that can break session start is
worse than no telemetry.
"""

from __future__ import annotations

import bisect
import datetime
import hashlib
import json
import os
from typing import Any

INJECTION_LOG = "injections.jsonl"
# v2: the row carries the FULL session id. v1 rows stored an 8-char
# prefix, which collides at team scale — two sessions sharing a prefix
# would both inherit one receipt's outcome. Legacy v1 rows are still
# read, but they join to a session only when the prefix is unambiguous
# among the sessions being classified (see classify_read_path).
SCHEMA = "ctx-injections/v2"
# Legacy prefix-pool receipts come in TWO on-disk shapes: rows with no
# schema field at all (the earliest writer) AND rows that stamped the
# schema string explicitly as v1 (a later pre-v2 writer). Both store an
# 8-char session prefix and fold under by_prefix. Recognising ONLY the
# absent-field form silently rejected every explicit-v1 row as
# "unknown/future schema" — 11 real emission receipts in this repo's
# own ledger were discarded as malformed (found 2026-08-23). v1 is a
# KNOWN PAST schema; TC-11's rule that a genuinely unknown/future
# schema is malformed still holds.
LEGACY_SCHEMA = "ctx-injections/v1"

# outcome values
INJECTED = "injected"   # non-empty context handed to the agent
EMPTY = "empty"         # hook ran, had nothing to say (fresh repo, or a gap)
FAILED = "failed"       # hook raised; the session started with no memory

# What started the session, from the ``source`` field of Claude Code's
# SessionStart input. Only these values persist; anything else is
# "other" (TM-7: no caller-supplied string reaches a row). A payload with
# no ``source`` leaves no ``trigger`` key: absent is not zero.
TRIGGERS = ("startup", "resume", "clear", "compact")
OTHER_TRIGGER = "other"

# A receipt pairs with a transcript record of the same text written at
# or after it and less than this many seconds after it. The receipt's time is cut to whole
# seconds and Claude Code writes its record as the hook exits, so real
# pairs sit well under one second apart; an unchanged ledger repeats the
# same text at every start, so a hash match alone would pair a dropped
# start with a later one.
SESSION_START_WINDOW_S = 10


def _bounded_trigger(value: object) -> str:
    return value if value in TRIGGERS else OTHER_TRIGGER  # type: ignore[return-value]


# TM-7: this journal is written where no scanner ever looks, so it must
# never receive free exception text — a message can embed secret bytes
# (a token inside an OSError path). Only these stable codes persist;
# anything else is coerced to "unknown_error", never trusted.
ERROR_CODES = ("startup_read_failed", "egress_scan_failed",
               "emit_failed", "unknown_error")

# TM-7, second finding: a class NAME is caller-controlled text too. An
# identifier check does not bound it — "AKIAIOSFODNN7EXAMPLE" is a
# valid identifier, and type(secret, (Exception,), {}) mints a class
# whose __name__ IS the secret. So no class name is ever serialized:
# the exception OBJECT is classified into a fixed category set and
# only the category can reach a row — or a hook stderr line, or any
# other unscanned diagnostic channel (TM-14). The classifier lives in
# core.errors (Finding 1, 2026-08-23) so core/agent/integrations all
# share ONE bounded vocabulary; re-exported here for the original
# TM-7 callers. Rows written before this rule carry raw class names;
# error_class is opaque display text to every reader either way.
from ..core.errors import (  # noqa: F401 — re-exported API
    ENCODING_ERROR,
    ERROR_CLASSES,
    IO_ERROR,
    RUNTIME_ERROR,
    UNKNOWN_EXCEPTION,
    classify_exception,
)


def record_injection(out_dir: str,
                     *,
                     session_id: str = "",
                     context: str = "",
                     outcome: str = "",
                     error: str = "",
                     exc: object = None,
                     gap_warning: bool = False,
                     outgoing_redactions: int = 0,
                     source: str = "session-start",
                     trigger: object = None) -> None:
    """Append one injection row. Never raises.

    ``error`` takes a stable code from :data:`ERROR_CODES`; ``exc`` the
    raising exception OBJECT, persisted only as its
    :func:`classify_exception` category. Free text handed to ``error``
    coerces to ``unknown_error``, and no parameter can put a
    caller-supplied string on the row (TM-7/TC-13). ``trigger`` is the
    harness's own ``source`` value: one of :data:`TRIGGERS` persists as
    itself, any other value as ``"other"``, and ``None`` (no ``source``
    in the payload) writes no ``trigger`` key."""
    try:
        text = context or ""
        if not outcome:
            outcome = INJECTED if text.strip() else EMPTY
        row: dict[str, Any] = {
            "ts": datetime.datetime.now(
                datetime.timezone.utc).isoformat(timespec="seconds"),
            "schema": SCHEMA,
            "session": (session_id or "").strip(),
            "source": source,
            "outcome": outcome,
            "bytes": len(text.encode("utf-8")),
            "sha256": (hashlib.sha256(text.encode("utf-8")).hexdigest()
                       if text else ""),
            "gap_warning": bool(gap_warning),
        }
        if trigger is not None:
            row["trigger"] = _bounded_trigger(trigger)
        if outgoing_redactions:
            # egress scan hits — the emitted bytes were already
            # type-only redacted; the count is the audit trail
            row["outgoing_redactions"] = int(outgoing_redactions)
        if error:
            row["error"] = (error if error in ERROR_CODES
                            else "unknown_error")
        if exc is not None:
            row["error_class"] = classify_exception(exc)
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, INJECTION_LOG), "a",
                  encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:  # noqa: BLE001 — telemetry never breaks session start
        pass


def _read_rows(ledger_dir: str):
    """``(dict_rows, malformed_lines)`` — or ``None`` when the log file
    is absent, which callers must report as unmeasured.

    Only dict rows are returned: a syntactically valid non-object line
    (``[]``, ``"x"``, ``null``, ``42``) is a malformed receipt to be
    counted, never a crash downstream. Bytes are decoded lossily
    (``errors="replace"``) so one invalid byte cannot blind the whole
    log; a line the replacement mangles past JSON is malformed too.
    """
    rows: "list[dict]" = []
    malformed = 0
    try:
        with open(os.path.join(ledger_dir, INJECTION_LOG),
                  encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if isinstance(row, dict):
                    rows.append(row)
                else:
                    malformed += 1
    except OSError:
        return None
    return rows, malformed


def read_injections(ledger_dir: str) -> "list[dict]":
    """Every parseable dict row, oldest first. Missing log → []."""
    got = _read_rows(ledger_dir)
    return got[0] if got is not None else []


# Fold precedence: one success proves an emission happened; a failure
# only proves an attempt broke; only a session whose every receipt says
# "empty" is known to have run clean with nothing to say.
_FOLD_PRECEDENCE = (INJECTED, FAILED, EMPTY)


def _receipt_session_outcome(row: dict):
    """``(session, outcome, kind)`` of a valid receipt, else ``None`` —
    the ONE definition of a valid receipt, shared by
    ``injection_stats`` and the fold so "attempted" and "folded" can
    never disagree about what counts. ``kind`` is the schema route
    (TM-5): ``"full"`` for a declared v2 row, ``"prefix"`` for a
    legacy schemaless v1 row; a row declaring any other schema is not
    a valid receipt."""
    session = str(row.get("session") or "").strip()
    outcome = str(row.get("outcome") or "")
    if not session or outcome not in _FOLD_PRECEDENCE:
        return None
    schema = str(row.get("schema") or "")
    if schema == SCHEMA:
        kind = "full"
    elif not schema or schema == LEGACY_SCHEMA:
        # legacy v1 in either on-disk shape: no schema field, OR the
        # field stamped explicitly as v1. Both are prefix-pool rows.
        kind = "prefix"
    else:                              # unknown/future schema (TC-11)
        return None
    return session, outcome, kind


def fold_emission_receipts(ledger_dir: str):
    """Deterministic per-session fold of emission receipts.

    ``None`` when the log file is absent — every session's emission is
    unmeasured. Otherwise::

        {"by_full":   {<full session id>: outcome},   # v2 receipts
         "by_prefix": {<8-char prefix>:  outcome},    # legacy v1 rows
         "malformed_rows": <int>,
         "rows": <int>}            # valid receipts that entered a fold

    Fold rule, order-independent: any ``injected`` receipt folds the
    session to ``injected``; otherwise any ``failed`` → ``failed``;
    otherwise ``empty``.

    Routing is by the row's DECLARED ``schema`` (TM-5): a
    ``ctx-injections/v2`` row folds under ``by_full`` no matter how
    short its id — an exactly-8-char v2 session must join exactly, not
    fall into the prefix pool where an unlucky collision makes it
    unmeasured. Rows with no schema field OR an explicit
    ``ctx-injections/v1`` schema are legacy v1 receipts: they stored
    only an 8-char prefix, which can collide, so they fold separately
    under ``by_prefix``; the join to a session is the
    CALLER's decision and must require the prefix to map to exactly
    one session — an ambiguous prefix is unmeasured, never split or
    duplicated (see ``classify_read_path``). A row declaring any OTHER
    schema is malformed: a future writer's receipts are counted, never
    misread under today's rules.

    A session with no receipt is simply absent and must be reported as
    UNMEASURED: absence of a receipt never proves "no emission", and no
    timestamp is consulted — checkpoint timestamps can be backfilled
    and prove nothing about when a session started.

    ``malformed_rows`` counts everything that cannot enter a fold —
    undecodable lines, non-object JSON, rows without a session, rows
    with an unknown outcome. Reported, never guessed at.
    """
    got = _read_rows(ledger_dir)
    if got is None:
        return None
    rows, malformed = got
    full_seen: "dict[str, set[str]]" = {}
    prefix_seen: "dict[str, set[str]]" = {}
    valid = 0
    for row in rows:
        rec = _receipt_session_outcome(row)
        if rec is None:
            malformed += 1
            continue
        session, outcome, kind = rec
        valid += 1
        bucket = full_seen if kind == "full" else prefix_seen
        bucket.setdefault(session, set()).add(outcome)

    def _fold(seen: "dict[str, set[str]]") -> "dict[str, str]":
        out: "dict[str, str]" = {}
        for key, outcomes in seen.items():
            for outcome in _FOLD_PRECEDENCE:
                if outcome in outcomes:
                    out[key] = outcome
                    break
        return out

    return {"by_full": _fold(full_seen), "by_prefix": _fold(prefix_seen),
            "malformed_rows": malformed, "rows": valid}


def injection_stats(ledger_dir: str) -> dict[str, Any]:
    """Push-path emission record. ``{}`` when nothing was ever logged —
    an absent log means "not measured", never "never injected", and the
    two must not be conflated (that conflation is exactly the bug this
    module exists to fix on the pull side).

    ``attempted`` counts VALID receipts only — the same definition the
    fold uses (``_receipt_session_outcome``) — so a semantically
    invalid object can never count as attempted here while being called
    malformed there."""
    got = _read_rows(ledger_dir)
    if got is None:
        return {}
    rows, malformed = got
    valid_rows: "list[tuple[dict, str]]" = []
    for row in rows:
        rec = _receipt_session_outcome(row)
        if rec is None:
            malformed += 1
        else:
            valid_rows.append((row, rec[1]))
    if not valid_rows and not malformed:
        return {}
    by_outcome: dict[str, int] = {}
    for _, outcome in valid_rows:
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
    sizes = [int(r.get("bytes") or 0) for r, outcome in valid_rows
             if outcome == INJECTED]
    stats: dict[str, Any] = {
        # names the quantity so no reader has to infer it from a label
        "measures": "emitted_to_hook_stdout",
        "attempted": len(valid_rows),
        "injected": by_outcome.get(INJECTED, 0),
        "empty": by_outcome.get(EMPTY, 0),
        "failed": by_outcome.get(FAILED, 0),
        "malformed_rows": malformed,
        "gap_warnings": sum(1 for r, _ in valid_rows
                            if r.get("gap_warning")),
        "emit_success_rate": (round(
            by_outcome.get(INJECTED, 0) / len(valid_rows), 3)
            if valid_rows else None),
        "injected_bytes": ({"min": min(sizes), "max": max(sizes),
                            "mean": round(sum(sizes) / len(sizes), 1)}
                           if sizes else {}),
    }
    by_trigger: dict[str, int] = {}
    unrecorded = 0
    for row, _ in valid_rows:
        if "trigger" in row:
            key = _bounded_trigger(row.get("trigger"))
            by_trigger[key] = by_trigger.get(key, 0) + 1
        else:
            unrecorded += 1
    # what started each session, where the hook recorded it; rows from
    # before the field existed (or from a harness with no `source`) are
    # counted as unrecorded, never folded into a value
    stats["by_trigger"] = dict(sorted(by_trigger.items()))
    stats["trigger_unrecorded"] = unrecorded
    if valid_rows:
        latest = valid_rows[-1][0]
        stats["latest"] = {"outcome": latest.get("outcome"),
                           "bytes": latest.get("bytes"),
                           "sha256": str(latest.get("sha256") or "")[:16],
                           "ts": latest.get("ts")}
    return stats


def _parse_ts(value: object):
    """An aware UTC datetime from an ISO timestamp, else ``None``."""
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return when.astimezone(datetime.timezone.utc)


SEEN = "seen"
NOT_SEEN = "not_seen"
CANNOT_TELL = "cannot_tell"
_CHECK_STATES = (SEEN, NOT_SEEN, CANNOT_TELL)


def _most_pairs(records, free, times, taken, window) -> int:
    """How many of ``records`` (``(time, sha256)``, in time order) can still
    pair one to one with the receipts in ``free`` that are not in ``taken``.

    Each record takes the earliest free receipt of its text inside its
    window. A record only pairs with a receipt of its own text, so each
    text can be counted on its own. Within one text, a record's window
    holds a run of that text's receipts in time order, and both ends of
    the run only move later as the record's time does, so this greedy pass
    finds the largest number of pairs."""
    used = set(taken)
    count = 0
    for at, sha in records:
        low = bisect.bisect_right(times, at - window)
        for spot in range(low, bisect.bisect_right(times, at)):
            if free[spot][2] not in used and free[spot][3] == sha:
                used.add(free[spot][2])
                count += 1
                break
    return count


def check_session_starts(ledger_dir: str, journal_rows) -> dict[str, Any]:
    """Pair each ``injected`` receipt with the transcript's own record of
    the start: ``seen`` / ``not_seen`` / ``cannot_tell``. ``{}`` when the
    receipt log is absent (unmeasured, never "none seen").

    ``journal_rows`` are checkpoint journal rows; the LAST row per session
    is used, since every checkpoint re-reads the whole transcript. Its
    ``session_start_records`` lists ``[timestamp, sha256]`` for each
    SessionStart record Claude Code wrote, and ``last_assistant_ts`` how
    far the transcript had got.

    Per receipt (session S, time t, sha256 h):

    - ``seen``: a record in S's row with sha256 h, written at or after t
      and less than :data:`SESSION_START_WINDOW_S` seconds after it, was
      paired with this receipt. Pairing is one to one and pairs as many
      records as it can; among the ways to do that, records taken in time
      order each prefer the nearest earlier receipt of their text.
    - ``not_seen``: no record was paired with it, the receipt came from
      the Claude Code hook (it has a ``trigger``), S's transcript records
      SessionStart output at all (one record or more), and an assistant
      turn came :data:`SESSION_START_WINDOW_S` seconds or more after t.
      Two kinds of record could still be this start, so either one keeps
      the receipt out of ``not_seen``: an unpaired record of the same text
      stamped up to the window's length before t (clock skew), and a
      record whose time cannot be read (no time zone, say) that has the
      same text or an entry too broken to show its text (not a
      ``[time, text]`` pair, or a text that is not a string).
    - ``cannot_tell``: anything else. That covers no checkpoint of S, a
      row without these fields (written before they existed, or for a
      transcript with no SessionStart record), a legacy receipt with an
      8-character session prefix, either kind of record above, and a
      session that has not yet moved past the window.

    The record is Claude Code's internal format, which can change without
    notice. ``seen`` means the transcript shows the start; nothing here
    says the model read it or used it.
    """
    got = _read_rows(ledger_dir)
    if got is None:
        return {}
    rows, _ = got
    last: dict[str, dict] = {}
    for row in journal_rows:
        if isinstance(row, dict):
            last[str(row.get("session", ""))] = row
    window = datetime.timedelta(seconds=SESSION_START_WINDOW_S)

    receipts = []
    for index, row in enumerate(rows):
        rec = _receipt_session_outcome(row)
        if rec is None or rec[1] != INJECTED:
            continue
        receipts.append((_parse_ts(row.get("ts")), index, rec, row))

    # Pair per session as many records as possible, one to one. Records go
    # in time order, and each takes the nearest earlier receipt of its
    # text inside the window (ties by file order) that still lets the
    # records after it reach that maximum, so a dropped start just before
    # a recorded one does not take its record, and no record is left
    # unpaired that some other pairing would have paired.
    by_session: dict[str, list[int]] = {}
    for at_index, (when, _, (session, _, kind), row) in enumerate(receipts):
        if kind == "full" and when is not None and row.get("sha256"):
            by_session.setdefault(session, []).append(at_index)
    paired: set[int] = set()
    leftover: dict[str, list] = {}      # unpaired records, per session
    untimed: dict[str, list] = {}       # text of records with no usable time
    for session, members in by_session.items():
        records = last.get(session, {}).get("session_start_records")
        if not isinstance(records, list):
            continue
        timed, unknown = [], []
        for position, record in enumerate(records):
            # a [time, text] pair whose text is a string; anything else
            # could be any start at all
            entry = (isinstance(record, list) and len(record) == 2
                     and isinstance(record[1], str))
            at = _parse_ts(record[0]) if entry else None
            if at is None:
                # None: an unreadable entry, which could be any start
                unknown.append(record[1] if entry else None)
            else:
                timed.append((at, position, record[1]))
        timed.sort()
        pending = [(at, sha) for at, _, sha in timed]
        # (time, file position, receipt, sha256), earliest first
        free = sorted((receipts[at_index][0], receipts[at_index][1],
                       at_index, receipts[at_index][3].get("sha256"))
                      for at_index in members)
        times = [entry[0] for entry in free]
        goal = _most_pairs(pending, free, times, set(), window)
        taken: set[int] = set()
        unpaired = []
        for step, (at, sha) in enumerate(pending):
            low = bisect.bisect_right(times, at - window)
            high = bisect.bisect_right(times, at)
            nearest_first = sorted(
                range(low, high), reverse=True,
                key=lambda spot: (free[spot][0], -free[spot][1]))
            choice = None
            for spot in nearest_first:
                at_index = free[spot][2]
                if at_index in taken or free[spot][3] != sha:
                    continue
                rest = _most_pairs(pending[step + 1:], free, times,
                                   taken | {at_index}, window)
                if len(taken) + 1 + rest == goal:
                    choice = at_index
                    break
            if choice is None:
                unpaired.append((at, sha))
            else:
                taken.add(choice)
        paired |= taken
        leftover[session] = unpaired
        untimed[session] = unknown

    states: dict[str, int] = {state: 0 for state in _CHECK_STATES}
    by_trigger: dict[str, dict[str, int]] = {}
    for at_index, (when, _, (session, _, kind), row) in enumerate(receipts):
        state = CANNOT_TELL
        journal = last.get(session) if kind == "full" else None
        records = (journal or {}).get("session_start_records")
        sha = row.get("sha256")
        if at_index in paired:
            state = SEEN
        elif (when is not None and sha and "trigger" in row
              and isinstance(records, list) and records
              # an unpaired record of the same text stamped just before
              # the receipt may be this start under clock skew
              and not any(s == sha and when - window <= at < when
                          for at, s in leftover.get(session, ()))
              # a record with no usable time could be this start
              and not any(s is None or s == sha
                          for s in untimed.get(session, ()))):
            moved = _parse_ts((journal or {}).get("last_assistant_ts"))
            if moved is not None and moved >= when + window:
                state = NOT_SEEN
        states[state] += 1
        key = (_bounded_trigger(row.get("trigger")) if "trigger" in row
               else "unrecorded")
        bucket = by_trigger.setdefault(
            key, {name: 0 for name in _CHECK_STATES})
        bucket[state] += 1
    return {
        "measures": "sessionstart_record_in_transcript",
        "window_s": SESSION_START_WINDOW_S,
        "checked": len(receipts),
        **states,
        "by_trigger": dict(sorted(by_trigger.items())),
    }
