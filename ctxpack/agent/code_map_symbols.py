"""Read top-level symbols for the briefing code map.

Uses ``ctxpack.core.code`` when the code extra is installed. Paths
that fall outside the ledger's repo, or that the parsers cannot read,
are skipped. Nothing here prints an absolute path.
"""

from __future__ import annotations

import os
from typing import Any, Optional, Sequence

_KEEP = frozenset({
    "function", "class", "component", "hook", "type", "const",
})
_BODY = frozenset({"function", "class", "component", "hook"})
_NODE_TYPES = frozenset({
    "function_definition", "class_definition",
    "function_declaration", "class_declaration",
    "lexical_declaration",
})
Row = tuple[str, str, int, int, str]


def load_symbol_files(
    ledger_dir: str, rows: Sequence[tuple[int, int, str, str]],
) -> tuple[tuple[str, int, int, str, tuple[str, ...]], ...]:
    """``(display, session_ord, turn, record_id, symbol_lines)``."""
    pending = _pending(rows, _roots(ledger_dir))
    if not pending:
        return ()
    parsers = _load_parsers()
    if parsers is None:
        return ()
    return _read(pending, parsers)


def _pending(
    rows: Sequence[tuple[int, int, str, str]], roots: tuple[str, ...],
) -> list[Row]:
    pending: list[Row] = []
    for session_ord, turn, record_id, raw in rows:
        resolved = _resolve(raw, roots)
        if resolved is None:
            continue
        display, abs_path = resolved
        if _language(display) is None:
            continue
        pending.append((display, abs_path, session_ord, turn, record_id))
    return pending


def _read(
    pending: Sequence[Row], parsers: Any,
) -> tuple[tuple[str, int, int, str, tuple[str, ...]], ...]:
    out = []
    seen: list[str] = []
    ordered = sorted(pending, key=_row_key)
    for display, abs_path, session_ord, turn, record_id in ordered:
        if display in seen:
            continue
        seen.append(display)
        symbols = _symbols(abs_path, _language(display), parsers)
        if symbols is None:
            continue
        out.append((display, session_ord, turn, record_id, symbols))
    return tuple(out)


def _row_key(row: Row) -> tuple:
    display, _path, session_ord, turn, record_id = row
    return (-session_ord, -turn, display, record_id)


def _roots(ledger_dir: str) -> tuple[str, ...]:
    parent = os.path.dirname(os.path.abspath(ledger_dir))
    grand = os.path.dirname(parent)
    if grand and grand != parent:
        return (parent, grand)
    return (parent,)


def _resolve(raw: str, roots: tuple[str, ...]) -> Optional[tuple[str, str]]:
    text = (raw or "").strip().replace("\\", "/")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    if _is_absolute(raw, text):
        return _under_roots(raw, roots)
    display = "/".join(parts)
    for root in roots:
        candidate = os.path.join(root, *parts)
        if os.path.isfile(candidate):
            return display, candidate
    return None


def _is_absolute(raw: str, text: str) -> bool:
    if os.path.isabs(raw) or text.startswith("/"):
        return True
    return len(text) >= 3 and text[0].isalpha() and text[1] == ":"


def _under_roots(
    raw: str, roots: tuple[str, ...],
) -> Optional[tuple[str, str]]:
    native = raw.replace("\\", os.sep).replace("/", os.sep)
    if not os.path.isfile(native):
        return None
    full = os.path.abspath(native).replace("\\", "/")
    for root in roots:
        root_n = os.path.abspath(root).replace("\\", "/").rstrip("/")
        tail = _relative_tail(full, root_n)
        if tail and ".." not in tail.split("/"):
            return tail, native
    return None


def _relative_tail(full: str, root_n: str) -> Optional[str]:
    prefix = root_n + "/"
    if full.startswith(prefix):
        return full[len(prefix):]
    if len(full) < len(prefix):
        return None
    head = full[:len(prefix)]
    if head.casefold() == prefix.casefold():
        return full[len(prefix):]
    return None


def _language(display: str) -> Optional[str]:
    low = display.lower()
    if low.endswith(".py"):
        return "python"
    if low.endswith(".tsx") or low.endswith(".ts"):
        return "tsx"
    return None


def _load_parsers() -> Any:
    try:
        from ctxpack.core.code.parser import parse_python
        from ctxpack.core.code.parser_tsx import parse_tsx
        from ctxpack.core.code.symbols import extract_symbols
        from ctxpack.core.code.tsx import extract_symbols_tsx
    except ImportError:
        return None
    return (parse_python, parse_tsx, extract_symbols, extract_symbols_tsx)


def _symbols(
    path: str, language: Optional[str], parsers: Any,
) -> Optional[tuple[str, ...]]:
    if language is None:
        return None
    parse_python, parse_tsx, extract_py, extract_tsx = parsers
    try:
        if language == "tsx":
            result = parse_tsx(path)
            found = extract_tsx(result)
        else:
            result = parse_python(path)
            found = extract_py(result)
    except (OSError, UnicodeError, ValueError):
        return None
    return _lines(result, found)


def _lines(result: Any, found: Sequence[Any]) -> tuple[str, ...]:
    kept = [sym for sym in found if getattr(sym.kind, "value", "") in _KEEP]
    kept.sort(key=lambda sym: (
        sym.line_start, sym.byte_start, sym.name, sym.kind.value))
    lines = []
    for sym in kept:
        shown = _signature(result.source, sym, result.root) or sym.name
        lines.append(f"  - `{' '.join(shown.split())}`")
    return tuple(lines)


def _signature(source: bytes, symbol: Any, root: Any) -> str:
    if symbol.kind.value not in _BODY:
        return _first_line(source[symbol.byte_start:symbol.byte_end])
    node = root.descendant_for_byte_range(symbol.byte_start, symbol.byte_end)
    while node is not None:
        matched = (
            node.type in _NODE_TYPES and node.start_byte == symbol.byte_start)
        body = node.child_by_field_name("body") if matched else None
        if body is not None:
            raw = source[symbol.byte_start:body.start_byte]
            return " ".join(raw.decode("utf-8", "replace").split()).rstrip()
        if matched:
            break
        node = node.parent
    return _first_line(source[symbol.byte_start:symbol.byte_end])


def _first_line(blob: bytes) -> str:
    text = blob.decode("utf-8", errors="replace")
    return " ".join(text.split("\n", 1)[0].split()).rstrip()
