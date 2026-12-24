"""Omission tail for a budgeted brief.

:data:`MANIFEST_HOLD_CHARS` is the fixed room for the sorted id list.
Open constraints are named outside that list, one line each, never as
a count. Ids are lowercase. Recall is ``ctxpack session why <id>``.

When that tail does not fit, :func:`bounded_tail` takes its place. It names
as many open constraints as fit, and its last line counts everything it did
not name and gives the command that prints it.
"""

from __future__ import annotations

import re
from typing import Sequence

MANIFEST_HOLD_CHARS = 480
RECALL_LINE = "Recall: `ctxpack session why <id>`."
_FACT_ID_RE = re.compile(r"^[0-9a-f]{16}$|^[0-9a-f]{64}$")
_NAMED = "Omitted by budget: open constraints are named below."


def is_fact_id(value: str) -> bool:
    return _FACT_ID_RE.fullmatch((value or "").strip().lower()) is not None


def count_clause(
    dropped: dict, priority: Sequence[str], nouns: dict,
    *, budget: int, unit: str,
) -> str:
    """Count line for every dropped kind except open constraints."""
    parts: list[str] = []
    for name in priority:
        if name == "constraints":
            continue
        count = int(dropped.get(name, 0))
        if count <= 0:
            continue
        singular, plural = nouns[name]
        word = singular if count == 1 else plural
        parts.append(f"dropped {count} {word}")
    if not parts:
        return ""
    joined = ", ".join(parts)
    larger = budget * 2 if budget > 0 else 12000
    return (
        f"Omitted by budget: {joined}. "
        f"Run `ctxpack brief --budget {larger} --unit {unit}` "
        f"or `ctxpack brief --format json` "
        f"or inspect the ledger to fetch."
    )


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def constraint_lines(pairs: Sequence[tuple[str, str]], room: int) -> list[str]:
    """Name every constraint. Full text while ``room`` allows, else the id."""
    lines: list[str] = []
    used = 0
    for fid, text in sorted(pairs, key=lambda pair: pair[0]):
        full = f"- `{fid}`: {_one_line(text)}"
        short = f"- `{fid}`"
        line = full if used + len(full) + 1 <= room else short
        lines.append(line)
        used += len(line) + 1
    return lines


def id_line(ids: Sequence[str], room: int) -> str:
    """Sorted unique ids that fit in ``room``, with ``+N`` for the rest."""
    ordered = sorted({
        item.strip().lower() for item in ids if is_fact_id(item)
    })
    if not ordered or room < len("Omitted ids: a."):
        return ""
    chosen: list[str] = []
    for index, fid in enumerate(ordered):
        rest = len(ordered) - (index + 1)
        extra = f",+{rest}" if rest else ""
        trial = f"Omitted ids: {','.join(chosen + [fid])}{extra}."
        if len(trial) > room:
            break
        chosen.append(fid)
    if not chosen:
        return ""
    rest = len(ordered) - len(chosen)
    extra = f",+{rest}" if rest else ""
    return f"Omitted ids: {','.join(chosen)}{extra}."


def dropped_facts(items: Sequence, shown_ids: set[str]) -> tuple[list, list]:
    """``(constraint pairs, other fact ids)`` for rows that were not shown."""
    constraints: list[tuple[str, str]] = []
    others: list[str] = []
    for item in items:
        if item.record_id in shown_ids:
            continue
        if item.link_role == "rationale":
            if is_fact_id(item.record_id):
                others.append(item.record_id)
            continue
        if item.kind == "constraints":
            constraints.append((item.record_id, item.text))
            continue
        if is_fact_id(item.record_id):
            others.append(item.record_id)
    return constraints, others


def more_line(dropped: dict, priority: Sequence[str], nouns: dict,
              command: str) -> str:
    """``... and 12 more constraints, 3 more decisions; run `command`.``"""
    parts = []
    for name in priority:
        count = int(dropped.get(name, 0))
        if count > 0:
            parts.append(f"{count} more {nouns[name][0 if count == 1 else 1]}")
    return f"... and {', '.join(parts)}; run `{command}`." if parts else ""


def is_bounded(tail: str) -> bool:
    """Whether ``tail`` ends with :func:`more_line`."""
    return tail.rpartition("\n")[2].startswith("... and ")


def bounded_tail(
    dropped: dict, constraints: Sequence[tuple[str, str]],
    other_ids: Sequence[str], priority: Sequence[str], nouns: dict,
    *, room: int, command: str,
) -> str:
    """An omission block of at most ``room`` characters.

    ``constraints`` are named in the order given, with their full text while
    it fits, else by id. The block is never shorter than its first and last
    line, so the caller checks that those fit.
    """
    def last(named: int) -> str:
        rest = dict(dropped)
        rest["constraints"] = rest.get("constraints", 0) - named
        return more_line(rest, priority, nouns, command)

    # Naming a row can only shorten the last line, so its longest form is held.
    left = room - len(last(0)) - 1
    title = [_NAMED, "## Omitted constraints"]
    names: list[str] = []
    used = len("\n".join(title)) + len(RECALL_LINE) + 1
    for fid, text in constraints:
        for line in (f"- `{fid}`: {_one_line(text)}", f"- `{fid}`"):
            if used + len(line) + 1 <= left:
                names.append(line)
                used += len(line) + 1
                break
        else:
            break
    parts = [*title, *names] if names else ["Omitted by budget:"]
    if not names:
        used = len(parts[0]) + len(RECALL_LINE) + 1
    listed = id_line(other_ids, min(MANIFEST_HOLD_CHARS, left - used - 1))
    if listed:
        parts.append(listed)
    if names or listed:
        parts.append(RECALL_LINE)
    closing = last(len(names))
    return "\n".join([*parts, closing] if closing else parts)


def render_tail(
    count: str, constraints: Sequence[tuple[str, str]],
    other_ids: Sequence[str], *, hold: int = MANIFEST_HOLD_CHARS,
) -> str:
    """The omission block. Empty when nothing was dropped."""
    names = constraint_lines(constraints, hold) if constraints else []
    listed = id_line(other_ids, hold)
    if not count and not names and not listed:
        return ""
    head = count or (_NAMED if names else "")
    parts: list[str] = []
    if head:
        parts.append(head)
    if names:
        parts.append("## Omitted constraints")
        parts.extend(names)
    if listed:
        parts.append(listed)
    if names or listed:
        parts.append(RECALL_LINE)
    return "\n".join(parts)
