"""One budgeted briefing for the hook, the CLI, Python, and MCP.

Priority (highest first, overridable from ``[brief]`` in ``ctxpack.toml``):

1. conflicts — unresolved supersession, forks, changed choices, retractions
2. constraints — open constraints
3. decisions
4. dead_ends — ``FAILED-APPROACH`` rows
5. unmarked: user sentences banked on wording, without a marker line.
   They are not binding. Unmarked assistant decisions are only counted
6. plan — ``plan.md`` or ``plan.json`` in the ledger, when present
7. files — names only, scratch/temp/generated paths left out

The brief is composed first as if no unmarked row existed. One line that
counts the unmarked rows and names the command that lists them, and the
rows themselves, then use the space left over: see :func:`_add_unmarked`.

A code map of those files may follow: top-level symbols and one-line
signatures from the structural graph. It uses at most
``code_map_share`` of the budget (default 0.2). A floor
(``code_map_floor``, default 0.1) is reserved first, taken from the
lowest-priority fact sections. Open constraints and decisions are
never dropped to fund it. The map drops whole files, lowest priority
first, and never cuts a line. ``code_map=False`` omits it.

Inside a kind, newest first: the session with the last live checkpoint,
then the turn. Ties break by record id ascending.
Plan steps stay in file order.
Near-duplicates (whitespace, case, cosmetic punctuation) collapse before
the budget runs; a collapsed duplicate is not a live fact and is not a
budget drop. Texts that differ in any other mark, such as an operator, a
sign, a decimal point or a path separator, are different facts. Every
mark in a code span or in square brackets counts. A fact that does not
fit is omitted whole. The omission tail names that count per kind, except
open constraints, which are named one line each. Dropped fact ids are
listed, sorted, in a fixed 480-character room. ``ctxpack session why
<id>`` recalls one. When that tail does not fit, or would push out one of the
first conflicts, a bounded one follows those conflicts. It names the
constraints it has room for, and ends with how many more there are and
the command that prints them. Only captured context and the ack lines
come after it. A ``Rationale:`` or ``Rejected:`` line that
links to a shown decision or constraint is indented under that anchor
when it fits.

``chars`` counts code points after ``\\n`` normalization. ``tokens``
is the offline estimate in :func:`ctxpack.core.tokens.count_budget`.
Neither unit imports tiktoken or opens a socket.

Without ``ack``, the same ledger and arguments produce the same bytes.
``ack=True`` appends ``CTX-Ack: <token>`` and a one-line echo instruction.
Those lines are stripped at capture time and are not ledger facts.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, field
from functools import partial
from typing import Iterable, Optional, Sequence

from ..core.packer.toml_parser import toml_parse
from ..core.rank import INVALID_ROWS, skip_reason
from ..core.tokens import count_budget, normalize_newlines
from .brief_links import place_linked, render_brief
from .brief_omit import (
    MANIFEST_HOLD_CHARS, bounded_tail, count_clause, dropped_facts, is_bounded,
    render_tail,
)
from .code_map import (
    DEFAULT_CODE_MAP_FLOOR,
    DEFAULT_CODE_MAP_SHARE,
    collect_files,
    fit_code_map,
    insert_map,
    section_allowance,
)
from .ledger import (
    _kind_of,
    _kv,
    _primary_value,
    _sections,
    _turn_of,
    committed_events,
    committed_paths,
    journal_session_order,
    note_skipped,
    read_session_document,
    recency_session_order,
)
from .live_set import (
    UNMARKED_TITLE, choice_was, ledger_live_set, said_at, unmarked_note,
    unmarked_note_short, unproven_line,
)
from .unmarked import EVENT, merge_rows

# When the budget is at least this many characters (or the token count of
# that many characters), live dead ends keep a minimum share so decisions
# cannot spend the whole budget.
_DEAD_END_FLOOR_CHARS = 1500

DEFAULT_BRIEF_BUDGET = 12000
DEFAULT_UNIT = "chars"
# An unmarked assistant decision. No surface renders one; callers count them.
UNMARKED_DECISION = "unmarked_decision"

DEFAULT_PRIORITY: tuple[str, ...] = (
    "conflicts",
    "constraints",
    "decisions",
    "dead_ends",
    "unmarked",
    "plan",
    "files",
)

_KIND_NOUNS = {
    "conflicts": ("conflict", "conflicts"),
    "constraints": ("constraint", "constraints"),
    "decisions": ("decision", "decisions"),
    "dead_ends": ("dead end", "dead ends"),
    "unmarked": ("unmarked instruction", "unmarked instructions"),
    "plan": ("plan item", "plan items"),
    "files": ("file", "files"),
}
_SECTION_TITLES = {
    "conflicts": "Conflicts and changed choices",
    "constraints": "Open constraints",
    "decisions": "Decisions",
    "dead_ends": "Dead ends",
    "unmarked": UNMARKED_TITLE,
    "plan": "Plan progress",
    "files": "Files",
}
_CONFLICT_SUBS = (
    ("ambiguous", "Supersession unresolved"),
    ("fork", "Conflicts (unresolved fork)"),
    ("changed", "Changed choices"),
    ("retracted", "Retracted"),
    ("stale", ""),
)
_SUB_RANK = {name: i for i, (name, _) in enumerate(_CONFLICT_SUBS)}
#: Room for the conflicts shown with the bounded omission notice.
LEAD_CONFLICT_CHARS = 2000
_CONFIG_NAMES = ("ctxpack.toml", ".ctxpack.toml")
# In a code span or in square brackets every mark counts. Those that the steps
# below could drop are swapped for lone surrogates, which no UTF-8 text holds,
# and swapped back in the key, so `a.b` in and out of a code span is one text.
_DUP_LITERAL_RE = re.compile(
    r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)|\[(?:[^\[\]]|\[[^\[\]]*\])*\]")
_DUP_DROPPABLE = ".,;:!?\u2026()*-\u2010\u2011\u2012\u2013\u2014\u2015\u2212\"'" \
    "\u2018\u2019\u201c\u201d\u00ab\u00bb"
_DUP_HIDE = {ord(mark): 0xD800 + i for i, mark in enumerate(_DUP_DROPPABLE)}
_DUP_SHOW = {hidden: mark for mark, hidden in _DUP_HIDE.items()}
# How a text is spelled, not what it says. Removed before marks are read, so
# that a sign or an operator is seen next to its operand.
_DUP_SPELLING = tuple((re.compile(pattern), new) for pattern, new in (
    (r"(?<![^\s\"'`(\[{])\*\*(?=[^\s*/.])(.+?)(?<=[^\s*/])\*\*(?![\w*/])", r"\1"),  # bold
    ("(?<=\\w)[\"'`\u2018\u2019\u201c\u201d\u00ab\u00bb](?=\\w)", " "),     # don't
    ("[\"'`\u2018\u2019\u201c\u201d\u00ab\u00bb]", ""),
    (r"[\u2010-\u2013\u2212]", "-"),
    (r"[\u2014\u2015]", " - "),
    # A dash is a minus, unless the word after it opens a clause.
    (r"(?<=\s)-+(?=\s+(?:not|and|or|but|because)\b)", " "),
))
# Every other mark is part of the fact, except a sentence mark in its usual
# place: after a word, before a space. A comma or colon inside a number stays.
_DUP_TOKEN_RE = re.compile(r"""
    (?P<cosmetic> (?<![\s.,;:!?\u2026])[.,;:!?\u2026]+(?=[\s)\]}]|\Z)
      | (?<=[^\W\d])[,;:](?=\w) | (?<=\w)[,;:](?=[^\W\d]) )
  | \w+ | (?P<mark>[^\w\s])(?P=mark)*
""", re.VERBOSE)
# Round brackets are an aside, unless there is arithmetic or logic to group.
_DUP_GROUPED_RE = re.compile(
    r"[+*%^&|!~\u00d7\u00f7]|[-/] \(|\) [-/]"
    r"|\b(?:not|and|or) \(|\) (?:not|and|or)\b")
_NOISE_SEGMENTS = frozenset({
    "tmp", "temp", "scratch", "filler", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache", ".git",
    ".tox", "htmlcov", ".venv", "venv",
})
# Output directories are noise only at the repo root. ``tools/build`` and
# ``docs/dist`` are real project paths.
_ROOT_NOISE_SEGMENTS = frozenset({"build", "dist"})
_NOISE_SUFFIXES = (".pyc", ".pyo", ".tmp", ".bak", ".swp", ".log", ".orig")
_SCRATCH_STEMS = ("tmp", "temp")
_SCRATCH_SEPARATORS = "_-."
_ACK_TOKEN_RE = re.compile(r"^[^\s]+$")
# The map floor may shrink these sections. Conflicts, constraints, and
# decisions stay at the full budget.
_MAP_PROTECTED = frozenset({"conflicts", "constraints", "decisions"})


@dataclass(frozen=True)
class BriefConfig:
    """Composer settings. Explicit arguments override a file."""

    budget: int = DEFAULT_BRIEF_BUDGET
    unit: str = DEFAULT_UNIT
    priority: tuple[str, ...] = DEFAULT_PRIORITY
    code_map: bool = True
    code_map_share: float = DEFAULT_CODE_MAP_SHARE
    code_map_floor: float = DEFAULT_CODE_MAP_FLOOR


@dataclass(frozen=True)
class _Item:
    kind: str
    record_id: str
    session_ord: int
    turn: int
    text: str
    subtype: str = ""
    parent_id: str = ""
    link_role: str = ""
    verbatim: bool = False
    label: str = ""
    scope: str = ""
    paths: str = ""


@dataclass
class BriefResult:
    """One composed briefing and the counts that explain it."""

    text: str
    unit: str
    budget: int
    shown: dict[str, int] = field(default_factory=dict)
    dropped: dict[str, int] = field(default_factory=dict)
    live: dict[str, int] = field(default_factory=dict)
    ack_token: str = ""
    diagnostics: tuple = ()
    # Record ids that did not fit. Not part of to_json(): brief JSON
    # stays the briefing. prompt-wrap prints these ids.
    omitted_ids: tuple[str, ...] = ()
    dropped_context: tuple[tuple[str, str], ...] = ()
    has_verbatim_context: bool = False

    def to_json(self) -> str:
        """JSON whose ``text`` field is the markdown briefing."""
        payload = {
            "budget": self.budget,
            "dropped": self.dropped,
            "live": self.live,
            "shown": self.shown,
            "text": self.text,
            "unit": self.unit,
        }
        if self.ack_token:
            payload["ack_token"] = self.ack_token
        if self.dropped_context:
            payload["dropped_context"] = [
                {"sha256": digest, "label": label}
                for digest, label in self.dropped_context
            ]
        return json.dumps(
            payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def load_brief_settings(ledger_dir: str = ".claude/ctx") -> BriefConfig:
    """``[brief]`` from the ledger dir, its parent, or that parent's parent.

    The nearest file wins. A missing file is the default budget, unit,
    and priority. The search does not use the process environment.
    """
    path = _find_settings(ledger_dir)
    return _config_from_file(path) if path else BriefConfig()


def _find_settings(ledger_dir: str) -> str:
    cur = os.path.abspath(ledger_dir)
    for _ in range(3):
        for name in _CONFIG_NAMES:
            path = os.path.join(cur, name)
            if os.path.isfile(path):
                return path
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def brief(
    ledger_dir: str = ".claude/ctx",
    *,
    budget: Optional[int] = None,
    unit: Optional[str] = None,
    ack: bool = False,
    ack_token: Optional[str] = None,
    done_milestones: Iterable[str] = (),
    priority: Optional[Sequence[str]] = None,
    code_map: Optional[bool] = None,
    code_map_share: Optional[float] = None,
    code_map_floor: Optional[float] = None,
) -> str:
    """Budgeted briefing text for ``ledger_dir``.

    Same bytes as the CLI and the MCP tool for the same ledger and
    arguments when ``ack`` is false. See :func:`brief_result` for the
    drop counts.
    """
    return brief_result(
        ledger_dir,
        budget=budget,
        unit=unit,
        ack=ack,
        ack_token=ack_token,
        done_milestones=done_milestones,
        priority=priority,
        code_map=code_map,
        code_map_share=code_map_share,
        code_map_floor=code_map_floor,
    ).text


def brief_result(
    ledger_dir: str = ".claude/ctx",
    *,
    budget: Optional[int] = None,
    unit: Optional[str] = None,
    ack: bool = False,
    ack_token: Optional[str] = None,
    done_milestones: Iterable[str] = (),
    priority: Optional[Sequence[str]] = None,
    code_map: Optional[bool] = None,
    code_map_share: Optional[float] = None,
    code_map_floor: Optional[float] = None,
) -> BriefResult:
    """Compose the briefing and the per-kind shown/dropped/live counts."""
    resolved_budget, resolved_unit, use_map, share, floor, order, token = (
        _brief_controls(
            ledger_dir, budget=budget, unit=unit, ack=ack,
            ack_token=ack_token, priority=priority, code_map=code_map,
            code_map_share=code_map_share, code_map_floor=code_map_floor))
    collected, diagnostics = _collect_items(
        ledger_dir, done_milestones=done_milestones, by_last_checkpoint=True)
    unmarked = unmarked_kinds(collected)
    collected, extra = split_unmarked(collected)
    context = [item for item in collected if item.verbatim]
    items = _collapse([item for item in collected if not item.verbatim], order)
    extra = _collapse(extra, order)
    live = _counts(items, order)
    reserve = _map_reserve(
        ledger_dir, items, resolved_budget, use_map, share, floor)
    main, chosen, tail = _fit(
        items, live, resolved_budget, resolved_unit, order,
        ack_token=token, reserve=reserve)
    block = ""
    if use_map and share > 0:
        block = fit_code_map(
            main, ledger_dir, _file_rows(items),
            budget=resolved_budget, unit=resolved_unit, share=share)
        main = insert_map(main, block)
    text, shown_context, dropped_context = _fit_context(
        main, context, resolved_budget, resolved_unit)
    if unmarked and (text or not (items or context)):
        # With marked rows and no room for any of them, or for the tail that
        # says so, a line about unmarked rows alone would mislead.
        text, rows = _add_unmarked(
            text, main, chosen, tail, block, extra, unmarked,
            resolved_budget, resolved_unit, order, token)
        chosen = chosen + rows
    shown = _counts(chosen, order)
    live["unmarked"] = _counts(extra, order)["unmarked"]
    dropped = _diff(live, shown, order)
    omitted = _omitted_record_ids(items + extra, chosen)
    if context:
        live["constraints"] = live.get("constraints", 0) + len(context)
        shown["constraints"] = shown.get("constraints", 0) + shown_context
        dropped["constraints"] = dropped.get("constraints", 0) + len(dropped_context)
        omitted = tuple(sorted(set(omitted).union(digest for digest, _ in dropped_context)))
    return BriefResult(
        text=text, unit=resolved_unit, budget=resolved_budget,
        shown=shown, dropped=dropped, live=live, ack_token=token,
        diagnostics=tuple(diagnostics), omitted_ids=omitted,
        has_verbatim_context=bool(context), dropped_context=dropped_context)


def unmarked_kinds(items: Sequence[_Item]) -> list[str]:
    """Ledger kind of every unmarked row in ``items``."""
    kind_of = {"unmarked": "CONSTRAINT", UNMARKED_DECISION: "DECISION"}
    return [kind_of[item.kind] for item in items if item.kind in kind_of]


def split_unmarked(items: Sequence[_Item]) -> tuple[list[_Item], list[_Item]]:
    """``(marked, extra)``: rows to fit first, and rows for the space left.

    ``extra`` holds unmarked user sentences and any rationale of an unmarked
    row. Unmarked decisions are left out. A ``Rejected:`` line is a marker
    line, so it stays in ``marked`` when its decision is unmarked.
    """
    loose = {item.record_id for item in items
             if item.kind in ("unmarked", UNMARKED_DECISION)}
    marked: list[_Item] = []
    extra: list[_Item] = []
    for item in items:
        if item.kind == UNMARKED_DECISION:
            continue
        if item.kind == "unmarked" or (
                item.link_role == "rationale" and item.parent_id in loose):
            extra.append(item)
        else:
            marked.append(item)
    return marked, extra


def fit_leftover(
    extra: Sequence[_Item], notes: Sequence[str], assemble, budget: int,
    unit: str,
) -> tuple[str, list[_Item]]:
    """Text and unmarked rows for the space a finished brief left over.

    ``assemble(rows, note)`` renders the finished brief plus these. A note
    is placed before any row, and the first that fits is used. ``("", [])``
    when none fits: a row never stands without the count.
    """
    for note in notes:
        if count_budget(assemble([], note), unit) <= budget:
            rows = _take(
                place_linked(extra),
                lambda shown: (assemble(shown, note), {}, {}), budget, unit)
            return assemble(rows, note), rows
    return "", []


def _add_unmarked(
    text: str, main: str, chosen: Sequence[_Item], tail: str, block: str,
    extra: Sequence[_Item], unmarked: Sequence[str], budget: int, unit: str,
    priority: Sequence[str], ack_token: str,
) -> tuple[str, list[_Item]]:
    """Add the count line and unmarked rows without moving anything else.

    ``text`` is the finished brief of the marked rows: ``main``, then the
    captured context. Every part of it is kept, so the result differs only
    by the unmarked section and the count line.
    """
    ack = _ack_block(ack_token) if ack_token else ""
    context = text[len(main):]
    if context and not main:
        context = "\n" + context

    def assemble(rows: Sequence[_Item], note: str) -> str:
        body = insert_map(
            _render([*chosen, *rows], tail, priority=priority), block)
        if is_bounded(tail):  # its last line stays last
            head = body.removesuffix(tail + "\n")
            return normalize_newlines(f"{head}{note}\n{tail}\n{ack}") + context
        return normalize_newlines(f"{body}{note}\n{ack}") + context

    notes = (unmarked_note(unmarked, "across all sessions"),
             unmarked_note_short(len(unmarked)))
    added, rows = fit_leftover(extra, notes, assemble, budget, unit)
    return added or text, rows


def _fit_context(
    text: str, context: Sequence[_Item], budget: int, unit: str,
) -> tuple[str, int, tuple[tuple[str, str], ...]]:
    """Give verbatim rows the space left by the ordinary brief."""
    prefix = text + ("\n" if text else "")
    heading = "## Captured context\n"
    shown = 0
    omitted: list[tuple[str, str]] = []
    captured = prefix + heading
    for item in sorted(context, key=lambda item: (
            item.subtype != "hook_context", not item.label,
            -item.session_ord, item.record_id)):
        line = item.text + "\n"
        if count_budget(captured + line, unit) <= budget:
            captured += line
            shown += 1
        else:
            omitted.append((item.record_id, item.label))
    if shown:
        text = captured
    omitted.sort()
    report = [
        f"- `{digest}`" + (f" — {label}" if label else "") + "\n"
        for digest, label in omitted
    ]
    if report:
        tail = ("\n" if text else "") + "## Omitted context\n" + "".join(report)
        if count_budget(text + tail, unit) <= budget:
            text += tail
    return text, shown, tuple(omitted)


def _config_from_file(path: str) -> BriefConfig:
    with open(path, encoding="utf-8") as handle:
        data = toml_parse(handle.read(), filename=path)
    table = data.get("brief") if isinstance(data, dict) else None
    if not isinstance(table, dict):
        return BriefConfig()
    budget = DEFAULT_BRIEF_BUDGET
    if "budget" in table:
        raw = table.get("budget")
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise ValueError(f"brief budget must be an integer, got {raw!r}")
        try:
            budget = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"brief budget must be an integer, got {raw!r}") from exc
        if budget < 0:
            raise ValueError("brief budget must be >= 0")
    unit = DEFAULT_UNIT
    if "unit" in table:
        unit = str(table.get("unit") or "").strip().lower()
        if unit not in ("chars", "tokens"):
            raise ValueError(
                f"unknown brief unit {unit!r}; expected chars or tokens")
    priority = DEFAULT_PRIORITY
    if "priority" in table:
        priority = _resolve_priority(table.get("priority"))
    enabled, share, floor = _code_map_settings(table)
    return BriefConfig(
        budget=budget, unit=unit, priority=priority,
        code_map=enabled, code_map_share=share, code_map_floor=floor)


def _require_share(raw: object) -> float:
    """``code_map_share`` must be a number in ``(0, 1]``."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(
            f"code_map_share must be > 0 and <= 1, got {raw!r}")
    try:
        share = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"code_map_share must be > 0 and <= 1, got {raw!r}") from exc
    if not (share > 0 and share <= 1):
        raise ValueError(
            f"code_map_share must be > 0 and <= 1, got {raw!r}")
    return share


def _brief_controls(
    ledger_dir: str, *, budget, unit, ack: bool, ack_token, priority,
    code_map, code_map_share, code_map_floor,
) -> tuple:
    """Resolve budget, unit, map knobs, priority, and the ack token."""
    settings = load_brief_settings(ledger_dir)
    resolved_budget = settings.budget if budget is None else int(budget)
    resolved_unit = settings.unit if unit is None else str(unit)
    use_map = settings.code_map if code_map is None else bool(code_map)
    share = (settings.code_map_share if code_map_share is None
             else _require_share(code_map_share))
    floor = (settings.code_map_floor if code_map_floor is None
             else _require_floor(code_map_floor))
    if resolved_unit not in ("chars", "tokens"):
        raise ValueError(
            f"unknown brief unit {resolved_unit!r}; expected chars or tokens")
    if resolved_budget < 0:
        raise ValueError("brief budget must be >= 0")
    order = _resolve_priority(priority if priority is not None
                              else settings.priority)
    token = ""
    if ack:
        token = ack_token if ack_token else secrets.token_hex(8)
        if not _ACK_TOKEN_RE.fullmatch(token):
            raise ValueError("ack token must be a single token with no whitespace")
    return (resolved_budget, resolved_unit, use_map, share, floor, order, token)


def _require_floor(raw: object) -> float:
    """``code_map_floor`` must be a number in ``[0, 1]``. Zero reserves nothing."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(
            f"code_map_floor must be >= 0 and <= 1, got {raw!r}")
    try:
        floor = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"code_map_floor must be >= 0 and <= 1, got {raw!r}") from exc
    if floor < 0 or floor > 1:
        raise ValueError(
            f"code_map_floor must be >= 0 and <= 1, got {raw!r}")
    return floor


def _code_map_settings(table: dict) -> tuple[bool, float, float]:
    """``code_map``, ``code_map_share``, and ``code_map_floor``."""
    enabled = True
    if "code_map" in table:
        raw = table.get("code_map")
        if not isinstance(raw, bool):
            raise ValueError(
                f"code_map must be true or false, got {raw!r}")
        enabled = raw
    share = DEFAULT_CODE_MAP_SHARE
    if "code_map_share" in table:
        share = _require_share(table.get("code_map_share"))
    floor = DEFAULT_CODE_MAP_FLOOR
    if "code_map_floor" in table:
        floor = _require_floor(table.get("code_map_floor"))
    return enabled, share, floor


def _map_reserve(
    ledger_dir: str, items: Sequence[_Item], budget: int,
    enabled: bool, share: float, floor: float,
) -> int:
    """Chars held for the map before lower-priority facts are fitted.

    Zero when the map is off, the floor is zero, or no source file resolves.
    The reserve never exceeds the share cap.
    """
    if not enabled or share <= 0 or floor <= 0 or budget <= 0:
        return 0
    if not collect_files(ledger_dir, _file_rows(items)):
        return 0
    cap = section_allowance(budget, share)
    ask = section_allowance(budget, floor)
    return min(ask, cap)


def _file_rows(items: Sequence[_Item]) -> tuple[tuple[int, int, str, str], ...]:
    """Touched-file rows in explicit priority order (newest first)."""
    rows = [
        (it.session_ord, it.turn, it.record_id, it.text)
        for it in items if it.kind == "files"
    ]
    rows.sort(key=lambda row: (
        -row[0], -row[1], row[3].replace("\\", "/"), row[2]))
    return tuple(rows)


def _resolve_priority(raw: object) -> tuple[str, ...]:
    """Known kinds in the requested order. Missing kinds follow, default order."""
    if raw is None:
        return DEFAULT_PRIORITY
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw if str(p).strip()]
    else:
        return DEFAULT_PRIORITY
    known = set(DEFAULT_PRIORITY)
    ordered: list[str] = []
    for name in parts:
        if name in known and name not in ordered:
            ordered.append(name)
    for name in DEFAULT_PRIORITY:
        if name not in ordered:
            ordered.append(name)
    return tuple(ordered)


def _collect_items(ledger_dir: str, *,
                   done_milestones: Iterable[str],
                   verbatim: bool = False,
                   by_last_checkpoint: bool = False,
                   ) -> tuple[list[_Item], list[dict]]:
    """Every item, and what could not be read. Sessions are numbered in
    first-checkpoint order, or by their last live checkpoint."""
    records, files, diagnostics = _load_ledger(ledger_dir)
    order = (recency_session_order if by_last_checkpoint
             else journal_session_order)(ledger_dir)
    index = {sid: i for i, sid in enumerate(order)}
    for sid in sorted({str(row.get("session") or "") for row in records} - set(index)):
        if sid:
            index[sid] = len(index)

    def _ord(session: str) -> int:
        return index.get(session or "", -1)

    live = ledger_live_set(ledger_dir, records, done_milestones=done_milestones)
    items: list[_Item] = []
    for amb in live.ambiguous:
        joined = ", ".join(f"`{match}`" for match in amb.matches) or "(none)"
        items.append(_Item(
            kind="conflicts",
            record_id=f"amb:{amb.token}",
            session_ord=10 ** 6,
            turn=0,
            subtype="ambiguous",
            text=f"- `{amb.token}` matches {joined}; not applied.",
        ))
    for target, by in live.unproven:
        items.append(_Item(
            kind="conflicts",
            record_id=f"order:{target}:{by}",
            session_ord=10 ** 6,
            turn=0,
            subtype="ambiguous",
            text=unproven_line(target, by),
        ))
    for fork_i, fork in enumerate(live.conflicts):
        roots = ", ".join(f"`{root}`" for root in fork.roots) or "(none)"
        lines = [
            f"- unresolved fork of {roots}; neither head supersedes the other.",
        ]
        for hid, text in fork.heads:
            shown = text if text else "(text not in this ledger)"
            lines.append(f"  - `{hid}`: {shown}")
        items.append(_Item(
            kind="conflicts",
            record_id=f"fork:{fork_i}:{fork.roots[0] if fork.roots else ''}",
            session_ord=10 ** 6,
            turn=0,
            subtype="fork",
            text="\n".join(lines),
        ))
    for repl in live.replacements:
        reason = f" — {repl.reason}" if repl.reason else ""
        was = choice_was(repl.old_text) if repl.old_text else "(not in ledger)"
        now = repl.new_text if repl.new_text else "(not in ledger)"
        items.append(_Item(
            kind="conflicts",
            record_id=repl.new_id or repl.old_id,
            session_ord=_ord(repl.session),
            turn=repl.turn,
            subtype="changed",
            text=(
                f"- `{repl.old_id}` → `{repl.new_id}`{reason}\n"
                f"  - was: {was}\n"
                f"  - now: {now}"
            ),
        ))
    for fid, reason in live.retracted:
        suffix = f" — {reason}" if reason else ""
        items.append(_Item(
            kind="conflicts",
            record_id=f"retract:{fid}",
            session_ord=10 ** 6,
            turn=0,
            subtype="retracted",
            text=f"- `{fid}` withdrawn{suffix}.",
        ))
    # A stale unmarked sentence was never binding, so it takes no space here.
    n = sum(not fact.unmarked for fact in live.stale)
    if n:
        noun = "item" if n == 1 else "items"
        items.append(_Item(
            kind="conflicts",
            record_id="stale",
            session_ord=-1,
            turn=0,
            subtype="stale",
            text=f"_Dropped {n} stale {noun} scoped to a done milestone._",
        ))

    kind_of = {
        "CONSTRAINT": "constraints",
        "DECISION": "decisions",
        "FAILED-APPROACH": "dead_ends",
    }
    for fact in live.facts:
        kind = kind_of.get(fact.kind)
        if fact.unmarked:
            kind = ("unmarked" if fact.kind == "CONSTRAINT"
                    else UNMARKED_DECISION)
        if not kind or not (fact.text or "").strip():
            continue
        parent = ""
        role = ""
        if kind == "dead_ends" and fact.linked_fact_id:
            parent = fact.linked_fact_id
            role = "rejected"
        items.append(_Item(
            kind=kind,
            record_id=fact.fact_id or fact.text,
            session_ord=_ord(fact.session),
            turn=fact.turn,
            text=fact.text if verbatim else fact.text.strip(),
            scope=fact.scope,
            paths=fact.paths,
            parent_id=parent,
            link_role=role,
        ))
    context = merge_rows(
        row["detail"] for row in committed_events(
            ledger_dir, diagnostics=diagnostics)
        if row.get("event") == EVENT
        and isinstance(row.get("detail"), dict)
    )
    for row in context:
        items.append(_Item(
            kind="constraints",
            record_id=row["sha256"],
            session_ord=_ord(row["session"]),
            turn=0,
            subtype=row["source"],
            text=row["text"],
            verbatim=True,
            label=row["label"],
        ))
    items.extend(_rationale_items(records, _ord, verbatim=verbatim))
    items.extend(_plan_items(ledger_dir, diagnostics))
    for row in files:
        path = str(row.get("text") or "").strip()
        if not path or _is_noise_path(path):
            continue
        items.append(_Item(
            kind="files",
            record_id=str(row.get("fact_id") or path),
            session_ord=_ord(str(row.get("session") or "")),
            turn=int(row.get("turn") or 0),
            text=path,
        ))
    return items, diagnostics


def _rationale_items(records: Sequence[dict], ord_of, *, verbatim: bool = False) -> list[_Item]:
    """Rationale rows. They render under the anchor, not as a section."""
    items: list[_Item] = []
    for row in records:
        if str(row.get("kind") or "").upper() != "RATIONALE":
            continue
        text = str(row.get("text") or "")
        fid = str(row.get("fact_id") or "").strip().lower()
        if not text.strip() or not fid:
            continue
        items.append(_Item(
            kind="rationales",
            record_id=fid,
            session_ord=ord_of(str(row.get("session") or "")),
            turn=int(row.get("turn") or 0),
            text=text if verbatim else text.strip(),
            parent_id=str(row.get("linked") or "").strip().lower(),
            link_role="rationale",
        ))
    return items


def _load_ledger(ledger_dir: str) -> tuple[list[dict], list[dict], list[dict]]:
    records: list[dict] = []
    files: list[dict] = []
    diagnostics: list[dict] = []
    for sid, path in committed_paths(ledger_dir).items():
        doc, diag = read_session_document(path)
        if diag is not None or doc is None:
            if diag is not None:
                diagnostics.append(diag)
            continue
        for section in _sections(doc):
            kind = _kind_of(section)
            fid = (_kv(section, "FACT-ID") or "").lower()
            text = _primary_value(section)
            turn = _turn_of(section)
            row = {
                "fact_id": fid,
                "kind": kind,
                "text": text,
                "turn": turn,
                "session": sid,
                "basis": _kv(section, "BASIS"),
                "supersedes": (_kv(section, "SUPERSEDES-FACT-ID") or "").lower(),
                "supersedes_reason": _kv(section, "SUPERSEDES-REASON"),
                "retracts": (_kv(section, "RETRACTS-FACT-ID") or "").lower(),
                "retract_reason": _kv(section, "REASON") if kind == "RETRACT" else "",
                "ambiguous": _kv(section, "ID-AMBIGUOUS"),
                "scope": _kv(section, "SCOPE"),
                "paths": _kv(section, "PATHS"),
                "linked": (_kv(section, "LINKED-FACT-ID") or "").lower(),
                **said_at(partial(_kv, section)),
            }
            records.append(row)
            if kind == "FILE" and text:
                files.append(row)
    return records, files, diagnostics


def _plan_items(ledger_dir: str, diagnostics: list[dict]) -> list[_Item]:
    """Plan steps. A plan that cannot be read costs the plan, not the brief,
    and an entry of plan.json that is not a step costs that entry."""
    md_path = os.path.join(ledger_dir, "plan.md")
    json_path = os.path.join(ledger_dir, "plan.json")
    rows: list[tuple[int, str]] = []
    if os.path.isfile(md_path):
        try:
            with open(md_path, encoding="utf-8") as handle:
                raw = normalize_newlines(handle.read())
        except (OSError, UnicodeDecodeError) as exc:
            diagnostics.append(note_skipped(md_path, skip_reason(exc)))
            return []
        for i, line in enumerate(raw.split("\n")):
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            rows.append((i, text))
    elif os.path.isfile(json_path):
        try:
            with open(json_path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, RecursionError) as exc:
            diagnostics.append(note_skipped(json_path, skip_reason(exc)))
            return []
        entries = payload.get("items", []) if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            diagnostics.append(note_skipped(json_path, INVALID_ROWS))
        else:
            bad = sum(not isinstance(entry, (str, dict)) for entry in entries)
            if bad:
                diagnostics.append(note_skipped(json_path, INVALID_ROWS, bad))
            for i, entry in enumerate(entries):
                if isinstance(entry, str):
                    text = entry.strip()
                elif isinstance(entry, dict):
                    text = str(entry.get("text") or entry.get("title") or "").strip()
                    status = str(entry.get("status") or "").strip()
                    if status and text:
                        text = f"{text} [{status}]"
                else:
                    text = ""
                if text:
                    rows.append((i, text))
    items: list[_Item] = []
    for i, text in rows:
        items.append(_Item(
            kind="plan",
            record_id=f"plan:{i:06d}",
            session_ord=0,
            # Line index, kept ascending by :func:`_collapse` for this kind.
            turn=i,
            text=text,
        ))
    return items


def _scratch_stem(name: str) -> bool:
    """True for a scratch filename, not a real source name.

    Exact stems ``tmp`` and ``temp`` (``tmp.py``, ``temp.c``) and
    ``tmp`` plus ``_``, ``-``, or ``.`` (``tmp_widget.py``) are scratch.
    ``template_engine.py``, ``temperature.py``, ``temp_sensor.c``, and
    ``scratchpad.py`` are not: ``temp`` is not matched as a prefix, and
    ``scratch`` / ``filler`` match directory segments only.
    """
    stem = name.lower()
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]
    if stem in _SCRATCH_STEMS:
        return True
    return (
        len(stem) > len("tmp")
        and stem.startswith("tmp")
        and stem[len("tmp")] in _SCRATCH_SEPARATORS
    )


def _is_noise_path(path: str) -> bool:
    norm = path.replace("\\", "/").strip()
    parts = [part for part in norm.split("/") if part not in ("", ".")]
    if not parts:
        return True
    name = parts[-1].lower()
    if name.endswith(_NOISE_SUFFIXES) or _scratch_stem(name):
        return True
    for index, part in enumerate(parts):
        low = part.lower()
        if low in _NOISE_SEGMENTS:
            return True
        if index == 0 and low in _ROOT_NOISE_SEGMENTS:
            return True
    return False


def _dup_key(item: _Item) -> str:
    """What the item says, without case, spacing and cosmetic punctuation.

    A mark that is not known to be cosmetic is kept: a duplicate shown twice
    costs a line, and a fact taken for a duplicate is lost without a word.
    """
    text = normalize_newlines(item.text).casefold()
    if item.kind == "files":  # one path, however the tool call spelled it
        return " ".join(text.replace("\\", "/").removeprefix("./").split())
    text = _DUP_LITERAL_RE.sub(lambda found: found[0].translate(_DUP_HIDE), text)
    for pattern, new in _DUP_SPELLING:
        text = pattern.sub(new, text)
    key = " ".join(found[0] for found in _DUP_TOKEN_RE.finditer(text)
                   if not found["cosmetic"])
    if not _DUP_GROUPED_RE.search(key.translate(_DUP_SHOW)):
        key = " ".join(re.sub(r"[()]", " ", key).split())
    return key.translate(_DUP_SHOW)


def _collapse(items: list[_Item], priority: Sequence[str]) -> list[_Item]:
    kind_rank = {name: i for i, name in enumerate(priority)}
    ordered = sorted(
        items,
        key=lambda it: (
            kind_rank.get(it.kind, 99),
            _SUB_RANK.get(it.subtype, 9),
            -it.session_ord,
            it.turn if it.kind == "plan" else -it.turn,
            it.record_id,
        ),
    )
    seen: set[tuple[str, str]] = set()
    out: list[_Item] = []
    for item in ordered:
        key = (item.kind, _dup_key(item) or item.record_id)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _counts(items: Sequence[_Item], priority: Sequence[str]) -> dict[str, int]:
    counts = {name: 0 for name in priority}
    for item in items:
        if item.kind in counts:
            counts[item.kind] += 1
    return counts


def _diff(live: dict[str, int], shown: dict[str, int],
          priority: Sequence[str]) -> dict[str, int]:
    return {name: live.get(name, 0) - shown.get(name, 0) for name in priority}


def _notice(dropped: dict[str, int], budget: int, unit: str,
            priority: Sequence[str]) -> str:
    """Count line. Open constraints are named by :func:`render_tail`."""
    return count_clause(
        dropped, priority, _KIND_NOUNS, budget=budget, unit=unit)


def _ack_block(token: str) -> str:
    return (
        f"CTX-Ack: {token}\n"
        f"Echo `CTX-Ack: {token}` in your next reply or commit message.\n"
    )


def _render(shown: Sequence[_Item], tail: str, *,
            priority: Sequence[str]) -> str:
    """Section body plus the omission tail."""
    return normalize_newlines(render_brief(
        shown, priority, _SECTION_TITLES, _CONFLICT_SUBS, tail))


def _dead_end_floor(unit: str) -> int:
    """Budget at which dead ends keep a minimum share.

    ``chars`` uses 1500. ``tokens`` uses the offline token count of 1500
    characters, so the two units describe the same floor.
    """
    if unit == "tokens":
        return count_budget("x" * _DEAD_END_FLOOR_CHARS, "tokens")
    return _DEAD_END_FLOOR_CHARS


def _with_dead_end_reserve(items: list[_Item], budget: int, unit: str,
                           priority: Sequence[str]) -> list[_Item]:
    """Consider a minimum of live dead ends before decisions spend the rest.

    Conflicts and constraints stay ahead of the reservation. When dead
    ends already outrank decisions, the list is unchanged. Below the
    floor, decisions may still use the whole budget.
    """
    n_dead = sum(1 for item in items if item.kind == "dead_ends")
    if n_dead <= 0 or budget < _dead_end_floor(unit):
        return list(items)
    try:
        decision_at = list(priority).index("decisions")
        dead_at = list(priority).index("dead_ends")
    except ValueError:
        return list(items)
    if dead_at <= decision_at:
        return list(items)
    protected = [item for item in items if item.kind == "dead_ends"]
    protected = protected[:min(2, len(protected))]
    protected_ids = {id(item) for item in protected}
    sequence: list[_Item] = []
    inserted = False
    for item in items:
        if item.kind == "decisions" and not inserted:
            sequence.extend(protected)
            inserted = True
        if id(item) in protected_ids:
            continue
        sequence.append(item)
    if not inserted:
        sequence.extend(protected)
    return sequence


def _take(
    items: Sequence[_Item], assemble, limit: int, unit: str,
    *, require_parent: bool = False,
) -> list[_Item]:
    """Add whole facts, in order, while the rendered text fits.

    A rationale is taken only after its anchor. A rejected line can
    still be taken alone and then renders in the dead-end section.
    """
    picked: list[_Item] = []
    ids: set[str] = set()
    for item in items:
        needs_anchor = item.link_role == "rationale" or (
            require_parent and bool(item.link_role))
        if needs_anchor and item.parent_id not in ids:
            continue
        text, _, _ = assemble(picked + [item])
        if count_budget(text, unit) <= limit:
            picked.append(item)
            ids.add(item.record_id)
    return picked


def _lowest_yieldable(
    chosen: Sequence[_Item], priority: Sequence[str],
) -> Optional[_Item]:
    """Last item of the lowest-priority kind that the map may shrink."""
    rank = {name: i for i, name in enumerate(priority)}
    kinds = sorted(
        {it.kind for it in chosen if it.kind not in _MAP_PROTECTED},
        key=lambda kind: rank.get(kind, 99))
    if not kinds:
        return None
    lowest = kinds[-1]
    for item in reversed(list(chosen)):
        if item.kind == lowest:
            return item
    return None


def _select(items: Sequence[_Item], assemble, budget: int, unit: str,
            reserve: int, priority: Sequence[str]) -> list[_Item]:
    """Fit every fact, then drop yieldable facts until ``reserve`` is free.

    Conflicts, constraints, and decisions are never removed.
    """
    chosen = _take(items, assemble, budget, unit)
    if reserve <= 0:
        return chosen
    target = max(0, budget - reserve)
    while chosen:
        text, _, _ = assemble(chosen)
        if count_budget(text, unit) <= target:
            return chosen
        victim = _lowest_yieldable(chosen, priority)
        if victim is None:
            return chosen
        chosen = [item for item in chosen if item is not victim]
    return chosen


def _assemble(shown, tail, *, live, priority, ack):
    """Rendered text, shown counts, and dropped counts for one selection."""
    shown_counts = _counts(shown, priority)
    dropped = _diff(live, shown_counts, priority)
    body = _render(shown, tail, priority=priority)
    text = body + ack if ack else body
    if text and not text.endswith("\n"):
        text += "\n"
    return normalize_newlines(text), shown_counts, dropped


def _floor_ids(items: Sequence[_Item], budget: int, unit: str) -> set[str]:
    """Dead ends the minimum-share rule put ahead of decisions."""
    if budget < _dead_end_floor(unit):
        return set()
    found: list[str] = []
    for item in items:
        if item.kind != "dead_ends":
            continue
        found.append(item.record_id)
        if len(found) == 2:
            break
    return set(found)


def _tail_for(items, chosen, budget, unit, priority, live, hold: int) -> str:
    _, _, dropped = _assemble(
        chosen, "", live=live, priority=priority, ack="")
    constraints, others = dropped_facts(
        items, {item.record_id for item in chosen})
    count = _notice(dropped, budget, unit, priority)
    return render_tail(count, constraints, others, hold=hold)


def _stabilize(items, select, budget, unit, priority, live):
    """Refit with a tail that does not evict the dead-end floor."""
    protected = _floor_ids(items, budget, unit)
    chosen = select("")
    for hold in (MANIFEST_HOLD_CHARS, 160, 80, 40, 0):
        candidate = chosen
        piece = ""
        for _ in range(4):
            new_piece = _tail_for(
                items, candidate, budget, unit, priority, live, hold)
            if new_piece == piece:
                break
            piece = new_piece
            candidate = select(piece)
        ids = {item.record_id for item in candidate}
        if protected <= ids:
            return candidate, piece
    return chosen, ""


def _omitted_record_ids(
    items: Sequence[_Item], chosen: Sequence[_Item],
) -> tuple[str, ...]:
    """Sorted record ids that were not kept. Set order is not used."""
    kept = {item.record_id for item in chosen if item.record_id}
    found: set[str] = set()
    out: list[str] = []
    for item in items:
        rid = item.record_id
        if not rid or rid in kept or rid in found:
            continue
        found.add(rid)
        out.append(rid)
    out.sort()
    return tuple(out)


def _fit(items: list[_Item], live: dict[str, int], budget: int, unit: str,
         priority: Sequence[str], *, ack_token: str,
         reserve: int = 0) -> tuple[str, list[_Item], str]:
    """Keep whole facts. The omission tail is part of the measured text.

    One oversized fact does not hide a smaller fact behind it. When the
    full tail does not fit, :func:`bounded_tail` replaces it, after the first
    conflicts, so the result is empty only when that tail's first and last
    line do not fit either. The code-map reserve is freed after the tail.
    Returns the text, the rows kept, and the tail.
    """
    ack = _ack_block(ack_token) if ack_token else ""
    items = place_linked(items)
    items = _with_dead_end_reserve(items, budget, unit, priority)
    if budget == 0:
        return "", [], ""

    def select(tail: str) -> list[_Item]:
        def assemble(shown):
            return _assemble(shown, tail, live=live, priority=priority, ack=ack)
        return _select(items, assemble, budget, unit, reserve, priority)

    chosen, tail = _stabilize(
        items, select, budget, unit, priority, live)
    for piece in (tail, ""):
        text, _, dropped = _assemble(
            chosen, piece, live=live, priority=priority, ack=ack)
        if count_budget(text, unit) <= budget:
            break
    else:
        text, chosen, piece, dropped = "", [], "", live
    if not any(dropped.values()):
        return text, chosen, piece

    command = _all_facts_command(items, live, unit, priority)

    def bounded(rows: Sequence[_Item], room: int) -> str:
        return bounded_tail(
            _diff(live, _counts(rows, priority), priority),
            *dropped_facts(items, {item.record_id for item in rows}),
            priority, _KIND_NOUNS, room=room, command=command)

    def size(rows: Sequence[_Item], piece: str) -> int:
        return count_budget(_assemble(
            rows, piece, live=live, priority=priority, ack=ack)[0], unit)

    # No more conflicts than fit just before the full tail does.
    notice = bounded([], 0)
    room = min(budget, size([], _tail_for(
        items, [], budget, unit, priority, live, MANIFEST_HOLD_CHARS)))
    lead = _lead_conflicts(
        items, priority, lambda rows: size(rows, notice) <= room)
    if text and piece and {id(item) for item in lead} <= {
            id(item) for item in chosen}:
        return text, chosen, piece

    # Rows were dropped and nothing says so, or the full tail takes the place
    # of a conflict that the shorter one leaves room for. Refit the rows with
    # room for the shortest notice, then let the notice use what is left. When
    # not one row fitted beside the full tail, only the first conflicts are
    # shown: the first budget that holds that tail would take others away.
    rows = select(notice) if chosen and not piece else lead
    unit_chars = 4 if unit == "tokens" else 1
    bare, _, _ = _assemble(rows, "x", live=live, priority=priority, ack=ack)
    short = bounded(rows, (budget - reserve) * unit_chars - len(bare) + 1)
    fitted, _, _ = _assemble(
        rows, short, live=live, priority=priority, ack=ack)
    if count_budget(fitted, unit) <= budget:
        return fitted, rows, short
    return text, chosen, piece


def _lead_conflicts(items: Sequence[_Item], priority: Sequence[str],
                    fits) -> list[_Item]:
    """The first conflicts, when they rank first, that ``fits`` accepts.

    At most :data:`LEAD_CONFLICT_CHARS`, and no row is passed over for a
    shorter one, so a budget that much larger has them beside the full tail.
    """
    lead: list[_Item] = []
    if priority[0] != "conflicts":
        return lead
    for item in items:
        if item.kind != "conflicts":
            continue
        rows = [*lead, item]
        if (len(_render(rows, "", priority=priority)) > LEAD_CONFLICT_CHARS
                or not fits(rows)):
            break
        lead = rows
    return lead


def _all_facts_command(items: Sequence[_Item], live: dict[str, int],
                       unit: str, priority: Sequence[str]) -> str:
    """The ``ctxpack brief`` call whose budget holds every fact."""
    text, _, _ = _assemble(items, "", live=live, priority=priority, ack="")
    # Room for a section title that moves while rows are added.
    size = (count_budget(text, unit) + 200) // 1000 * 1000 + 1000
    return f"ctxpack brief --budget {size} --unit {unit} --no-code-map"
