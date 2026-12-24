"""Append-only hook failure records.

Hooks stay fail-open. A failure also appends one JSON object to
``hook-failures.jsonl`` in the ledger directory. The row carries a
stable code and a bounded category. It does not carry exception text,
a class name, or a filesystem path.

``ctxpack status`` prints the recent rows, then each ledger line that is
damaged now, with its file and line number. ``ledger_damaged`` rows, one or
more for each checkpoint until the damage is gone, are only counted there: in
the list they would push the other failures out.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

from ..core.errors import ERROR_CLASSES, classify_exception
from .ledger import append_text, append_unlocked

HOOK_FAILURES = "hook-failures.jsonl"
SCHEMA = "ctx-hook-failures/v1"
STATUS_SCHEMA = "ctx-status/v1"
DEFAULT_LIMIT = 20
DAMAGED = "ledger_damaged"
CODES = frozenset({
    "checkpoint_failed",
    "startup_read_failed",
    "egress_scan_failed",
    "emit_failed",
    "hook_error",
    "ledger_lock_timeout",
    "ledger_tampered",
    DAMAGED,
})
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def record_hook_failure(
    ledger_dir: str,
    *,
    event: str,
    code: str,
    exc: Optional[BaseException] = None,
    session: str = "",
) -> None:
    """Append one failure row. Never raises."""
    try:
        from .filelock import LedgerLockTimeout

        stored = code if code in CODES else "hook_error"
        if isinstance(exc, LedgerLockTimeout):
            stored = "ledger_lock_timeout"
        category = classify_exception(exc) if exc is not None else "unknown_exception"
        if category not in ERROR_CLASSES:
            category = "unknown_exception"
        row = {
            "category": category,
            "code": stored,
            "event": _token(event, 40) or "unknown",
            "schema": SCHEMA,
            "session": _token(session, 80),
        }
        line = json.dumps(row, ensure_ascii=True, sort_keys=True) + "\n"
        path = os.path.join(ledger_dir, HOOK_FAILURES)
        if stored == "ledger_lock_timeout":
            # Waiting for the same lock again would lose the row that says
            # it was busy. Rows are only ever appended to this file.
            append_unlocked(path, line)
        else:
            append_text(path, line)
    except Exception:
        return


def record_argv_failure(argv: list[str], exc: BaseException) -> None:
    """Record a failure from the hook process guard. Never raises."""
    record_hook_failure(
        _ledger_from_argv(argv),
        event=_event_from_argv(argv),
        code="hook_error",
        exc=exc,
    )


def read_hook_failures(ledger_dir: str) -> list[dict[str, str]]:
    """Valid failure rows in file order. A missing file is an empty list."""
    path = os.path.join(ledger_dir, HOOK_FAILURES)
    rows: list[dict[str, str]] = []
    try:
        # One bad byte must not blind the report that names bad bytes.
        handle = open(path, encoding="utf-8", errors="replace", newline="\n")
    except OSError:
        return rows
    with handle:
        for line in handle:
            row = _parse_row(line)
            if row is not None:
                rows.append(row)
    return rows


def status_payload(
    ledger_dir: str, *, limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Recent failures, and present damage.

    ``limit`` is the tail of the file without its ``ledger_damaged`` rows.
    """
    from .ledger_damage import ledger_damage

    rows = read_hook_failures(ledger_dir)
    failures = [row for row in rows if row["code"] != DAMAGED]
    shown = failures[-limit:] if limit > 0 else []
    return {
        "hook_failures_shown": shown,
        "hook_failures_total": len(rows),
        "ledger_damage": ledger_damage(ledger_dir),
        "ledger_damaged_total": len(rows) - len(failures),
        "schema": STATUS_SCHEMA,
    }


def format_status(payload: dict[str, Any]) -> str:
    """Text report. One failure per line, file order, then the damage."""
    from .ledger_damage import describe_damage

    lines = [f"hook-failures-total: {payload['hook_failures_total']}"]
    for row in payload["hook_failures_shown"]:
        lines.append(
            f"{row['event']} {row['code']} {row['category']} "
            f"session={row['session']}"
        )
    if payload["ledger_damaged_total"]:
        lines.append(
            f"ledger-damaged-rows: {payload['ledger_damaged_total']} "
            "(counted above, not listed; damage still in the ledger is named below)")
    lines += map(describe_damage, payload["ledger_damage"])
    return "\n".join(lines) + "\n"


def format_status_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n"


def _token(value: str, limit: int) -> str:
    return _SAFE.sub("", value or "")[:limit]


def _parse_row(line: str) -> Optional[dict[str, str]]:
    raw = line.strip()
    if not raw:
        return None
    try:
        row = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(row, dict) or row.get("schema") != SCHEMA:
        return None
    out = {key: str(row.get(key) or "") for key in (
        "category", "code", "event", "session")}
    if out["code"] not in CODES:
        return None
    return out


def _ledger_from_argv(argv: list[str]) -> str:
    if "--out" in argv:
        index = argv.index("--out")
        if index + 1 < len(argv):
            return argv[index + 1]
    if "cursor" in argv or "--harness=cursor" in argv:
        return ".claude/ctx"
    from .ledger_root import resolve_ledger_root

    return os.path.join(resolve_ledger_root(), ".claude/ctx")


def _event_from_argv(argv: list[str]) -> str:
    if "hook" in argv:
        index = argv.index("hook")
        if index + 1 < len(argv) and not argv[index + 1].startswith("-"):
            return argv[index + 1]
    return "hook"
