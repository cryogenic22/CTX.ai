"""Name the ledger lines a checkpoint could not read, and what to do.

A checkpoint reads past a damaged line so that the new session is still
saved. The line keeps its bytes. It is never repaired here, because a guess
could undo or invent a retraction. This module says so each time: on stderr,
as a row of ``hook-failures.jsonl``, and in ``ctxpack status``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

from ..core.errors import warn
from .journal_integrity import JOURNAL, _lines, _row
from .ledger import committed_paths

EVENTS = "events.jsonl"
PROTECTED = "protected.json"
NOT_UTF8 = "not valid UTF-8"
NOT_OBJECT = "not a JSON object"
TOO_BIG = "a value too large for the JSON reader"
_SHOWN = 10


def _event(line: bytes) -> None:
    try:
        row = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise
    except (ValueError, RecursionError) as exc:
        raise ValueError(TOO_BIG) from exc
    if not isinstance(row, dict):
        raise ValueError(NOT_OBJECT)


def ledger_damage(ledger_dir: str) -> list[dict[str, Any]]:
    """``{"file", "reason", "lines"}`` for each file and reason. Read only.

    Journal rows are judged as the integrity check judges them. A session
    file or protected.json gives the first line that is not UTF-8.
    """
    found: list[dict[str, Any]] = []
    checks: tuple[tuple[str, Callable[[bytes], object]], ...] = (
        (JOURNAL, _row), (EVENTS, _event))
    for name, check in checks:
        lines: dict[str, list[int]] = {}
        for number, line in _lines(_bytes(os.path.join(ledger_dir, name))):
            try:
                check(line)
            except UnicodeDecodeError:
                lines.setdefault(NOT_UTF8, []).append(number)
            except (ValueError, RecursionError) as exc:
                reason = TOO_BIG if exc.args == (TOO_BIG,) else NOT_OBJECT
                lines.setdefault(reason, []).append(number)
        found += [{"file": name, "reason": reason, "lines": lines[reason]}
                  for reason in sorted(lines)]
    for path in [*committed_paths(ledger_dir).values(),
                 os.path.join(ledger_dir, PROTECTED)]:
        found += _text_damage(path)
    return found


def _text_damage(path: str) -> list[dict[str, Any]]:
    """The first line of a whole-file reader's text that is not UTF-8."""
    data = _bytes(path)
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [{"file": os.path.basename(path), "reason": NOT_UTF8,
                 "lines": [data.count(b"\n", 0, exc.start) + 1]}]
    return []


def _bytes(path: str) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""  # Missing, or a file its own reader already reports.


def damaged_lines(item: dict[str, Any]) -> str:
    """Where an item of :func:`ledger_damage` is, and why it cannot be read."""
    lines = item["lines"]
    where = ", ".join(map(str, lines[:_SHOWN]))
    if len(lines) > _SHOWN:
        where += f" and {len(lines) - _SHOWN} more"
    return (f"{item['file']} line{'s' if len(lines) != 1 else ''} {where} "
            f"({item['reason']})")


def describe_damage(item: dict[str, Any]) -> str:
    """One line for the user. It never quotes the damaged text."""
    name, reason = item["file"], item["reason"]
    if item.get("replaced"):
        advice = (
            "This checkpoint replaces the file with one packed from the session's "
            "transcript, so the damaged bytes are not kept and there is nothing to "
            "repair. If the transcript no longer holds the whole session, the "
            "missing facts are only in a backup or version control.")
    elif name == JOURNAL:
        advice = (
            "The journal row is kept as it is and new rows chain over its bytes, "
            "so `ctxpack verify` reports LEDGER_TAMPERED and the checkpoint the "
            "row recorded is not trusted. Do not edit a row that has a later row "
            "after it. Restore the whole ledger folder from a copy made before the "
            "damage, then run `ctxpack checkpoint` again for each later session.")
    elif name == EVENTS:
        advice = (
            "It is kept as it is and not used. SessionStart and `ctxpack brief` "
            "still give the brief, without it. If it retracted or superseded a "
            "fact, that was NOT applied from this line, and the damage hides which "
            "fact. Put the line back from a backup or version control, or correct "
            "it in an editor. If its text is lost, state the retraction or "
            "supersession again in a session, then delete the line.")
        if reason != NOT_OBJECT:
            advice += (" Until then `ctxpack brief --strict` refuses, and so does "
                       "`ctxpack verify` for every range whose base commit has "
                       "this file.")
    elif name == PROTECTED:
        advice = (
            "The file is kept as it is, and no protected subject is checked "
            "against decisions until that line is corrected in an editor.")
    else:
        advice = (
            "The file is kept as it is and none of its facts, retractions or "
            "supersessions are used. Restore it from a backup or version control, "
            "or write it again from its transcript with "
            "`ctxpack checkpoint --transcript <file>`.")
    return f"ctxpack: DAMAGED {damaged_lines(item)}. {advice}"


def report_damage(ledger_dir: str, session: str) -> list[str]:
    """Say what is damaged now, on stderr and in ``hook-failures.jsonl``."""
    return _report(ledger_dir, ledger_damage(ledger_dir), session)


def report_replaced(ledger_dir: str, path: str, session: str) -> list[str]:
    """The same for a session file that its own checkpoint is about to replace."""
    items = [{**item, "replaced": True} for item in _text_damage(path)]
    return _report(ledger_dir, items, session)


def _report(ledger_dir: str, items: list[dict[str, Any]], session: str) -> list[str]:
    """Record each item, then print it. Neither step can fail the checkpoint."""
    from .hook_failures import DAMAGED, record_hook_failure

    messages = []
    for item in items:
        messages.append(describe_damage(item))
        record_hook_failure(
            ledger_dir, event="checkpoint", code=DAMAGED,
            exc=UnicodeError() if item["reason"] == NOT_UTF8 else None,
            session=session)
        warn(messages[-1])
    return messages
