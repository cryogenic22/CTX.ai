"""Budgeted code map for the shipped briefing.

The map lists files touched in the ledger with one symbol per line.
It never cuts a line: a file that does not fit is dropped whole,
lowest priority first. ``share`` is the cap. The brief reserves
``floor`` (default 0.1) by shrinking lower-priority fact sections.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Sequence

from ..core.tokens import count_budget, normalize_newlines
from .code_map_symbols import load_symbol_files

DEFAULT_CODE_MAP_SHARE = 0.2
DEFAULT_CODE_MAP_FLOOR = 0.1
_MILLION = 1_000_000
FileRow = tuple[int, int, str, str]


@dataclass(frozen=True)
class MapFile:
    """One touched source file and its whole symbol lines."""

    display: str
    session_ord: int
    turn: int
    record_id: str
    symbols: tuple[str, ...]


def section_allowance(budget: int, share: float) -> int:
    """Integer share of ``budget``. ``0.2`` of 12000 is 2400."""
    if budget <= 0 or not (share > 0):
        return 0
    scaled = (Decimal(str(share)) * _MILLION).to_integral_value(ROUND_HALF_UP)
    parts = min(max(int(scaled), 0), _MILLION)
    return (budget * parts) // _MILLION


def fit_code_map(
    text: str,
    ledger_dir: str,
    rows: Sequence[FileRow],
    *,
    budget: int,
    unit: str,
    share: float,
) -> str:
    """A map that fits in ``share`` of ``budget`` and in the room ``text`` left.

    The caller places it with :func:`insert_map`. Empty when none fits.
    """
    if budget <= 0 or share <= 0 or not rows:
        return ""
    files = collect_files(ledger_dir, rows)
    if not files:
        return ""
    cap = section_allowance(budget, share)
    room = budget - count_budget(text, unit)
    limit = min(cap, max(0, room))
    while limit > 0:
        block = fit_map(files, limit, unit)
        if not block:
            return ""
        merged = insert_map(text, block)
        if _fits(block, merged, budget, cap, unit):
            return block
        limit -= _overflow(block, merged, budget, cap, unit)
    return ""


def collect_files(
    ledger_dir: str, rows: Sequence[FileRow],
) -> tuple[MapFile, ...]:
    """Symbol lines for ledger paths that resolve inside the repo."""
    loaded = load_symbol_files(ledger_dir, rows)
    return tuple(
        MapFile(display, session_ord, turn, record_id, symbols)
        for display, session_ord, turn, record_id, symbols in loaded
    )


def fit_map(files: Sequence[MapFile], limit: int, unit: str) -> str:
    """Keep highest-priority files. Drop the lowest whole file first."""
    if limit <= 0 or not files:
        return ""
    unique = _unique(sorted(files, key=_file_key))
    kept = list(unique)
    while True:
        text = _render(kept, len(unique) - len(kept))
        if count_budget(text, unit) <= limit:
            return text
        if not kept:
            return ""
        kept.pop()


def insert_map(text: str, block: str) -> str:
    """Place the map before the omission notice. Keep a trailing ack."""
    body_block = normalize_newlines(block).strip("\n")
    if not body_block:
        return text
    body, ack = _split_ack(normalize_newlines(text))
    merged = _place(body, body_block)
    if ack:
        if not merged.endswith("\n"):
            merged += "\n"
        merged += ack
    return normalize_newlines(merged)


def _fits(block: str, merged: str, budget: int, cap: int, unit: str) -> bool:
    return (count_budget(merged, unit) <= budget
            and count_budget(block, unit) <= cap)


def _overflow(block: str, merged: str, budget: int, cap: int, unit: str) -> int:
    over_budget = count_budget(merged, unit) - budget
    over_cap = count_budget(block, unit) - cap
    return max(over_budget, over_cap, 1)


def _unique(ordered: Sequence[MapFile]) -> list[MapFile]:
    unique: list[MapFile] = []
    seen: list[str] = []
    for item in ordered:
        if item.display in seen:
            continue
        seen.append(item.display)
        unique.append(item)
    return unique


def _render(kept: Sequence[MapFile], dropped: int) -> str:
    lines = ["## Code map"]
    for item in kept:
        lines.append(f"- `{item.display}`")
        lines.extend(item.symbols)
    if dropped > 0:
        noun = "file" if dropped == 1 else "files"
        lines.append(f"Code map dropped {dropped} {noun}.")
    return normalize_newlines("\n".join(lines) + "\n")


def _place(body: str, block: str) -> str:
    notice = body.find("Omitted by budget:")
    if notice == -1:
        head = body.rstrip("\n")
        return f"{head}\n\n{block}\n" if head else f"{block}\n"
    head = body[:notice].rstrip("\n")
    tail = body[notice:].strip("\n")
    if head:
        return f"{head}\n\n{block}\n{tail}\n"
    return f"{block}\n{tail}\n"


def _split_ack(text: str) -> tuple[str, str]:
    if text.startswith("CTX-Ack:"):
        return "", text
    marker = "\nCTX-Ack:"
    idx = text.rfind(marker)
    if idx == -1:
        return text, ""
    return text[:idx + 1], text[idx + 1:]


def _file_key(item: MapFile) -> tuple:
    return (-item.session_ord, -item.turn, item.display, item.record_id)
