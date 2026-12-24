"""Stateless handback of live facts with explicit step or path tags."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Sequence

from ..core.packer.toml_parser import toml_parse
from ..core.tokens import count_budget, normalize_newlines
from .brief import (
    UNMARKED_DECISION, _SECTION_TITLES, _Item, _collect_items, _find_settings,
    _take, fit_leftover, split_unmarked, unmarked_kinds,
)
from .brief_links import place_linked, render_brief
from .brief_omit import id_line
from .live_set import scope_ids, unmarked_note, unmarked_note_short
from .marker_bind import normalize_path, paths_match, paths_tokens, scope_token

_PRIORITY = ("constraints", "decisions", "dead_ends", "unmarked", "context")
_TITLES = {**_SECTION_TITLES, "context": "Captured context"}


@dataclass(frozen=True)
class StepBrief:
    text: str = ""
    ids: tuple[str, ...] = ()
    dropped_ids: tuple[str, ...] = ()
    unmarked: int = 0  # rows for this step that no marker line stated

    def to_json(self) -> str:
        return json.dumps({
            "text": self.text, "ids": self.ids, "dropped_ids": self.dropped_ids,
            "unmarked": self.unmarked,
        }, sort_keys=True, ensure_ascii=True) + "\n"


def _settings(ledger_dir: str) -> dict:
    path = _find_settings(ledger_dir)
    if not path:
        return {}
    data = toml_parse(Path(path).read_text(encoding="utf-8"), filename=path)
    table = data.get("step")
    return table if isinstance(table, dict) else {}


def _label_tags(value: object) -> tuple[str, str]:
    parts = value if isinstance(value, list) else [value]
    scopes = []
    globs = []
    for part in parts:
        if not isinstance(part, str):
            continue
        for token in part.split(","):
            if any(char in token for char in "/\\*?"):
                globs.append(token)
            else:
                scopes.append(token)
    return scope_token(",".join(scopes)), paths_tokens(",".join(globs))


def step_brief(
    ledger_dir: str, step: str, *, paths: Iterable[str] = (),
    done: Iterable[str] = (), seen: Iterable[str] = (),
    budget: int | None = None, unit: str | None = None,
) -> StepBrief:
    """Return whole, tagged ledger facts and the record IDs delivered."""
    step = step.strip()
    normalized = scope_token(step)
    if not normalized or "," in step or "\n" in step or "\r" in step:
        raise ValueError("step must be a single step or milestone ID")
    settings = _settings(ledger_dir)
    budget = settings.get("budget", 2000) if budget is None else budget
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
        raise ValueError("step budget must be a non-negative integer")
    unit = settings.get("unit", "chars") if unit is None else unit
    if unit not in ("chars", "tokens"):
        raise ValueError("step unit must be chars or tokens")
    paths = tuple(sorted({path for raw in paths if (path := normalize_path(raw))}))
    done = tuple(sorted({sid for raw in done for sid in scope_ids("", raw)}))
    seen_ids = {fid.strip().lower() for fid in sorted(set(seen))}
    labels = settings.get("labels", {})
    if not isinstance(labels, dict):
        labels = {}
    items, _ = _collect_items(ledger_dir, done_milestones=done, verbatim=True)
    selected: list[_Item] = []
    skipped = False  # a row for this step was left out because of ``seen``
    for item in items:
        if item.verbatim:
            if not item.label or item.label not in labels:
                continue
            scope, globs = _label_tags(labels[item.label])
            item = replace(item, kind="context", scope=scope, paths=globs)
            if scope and set(scope_ids("", scope)).issubset(done):
                continue
        if item.kind in (*_PRIORITY, UNMARKED_DECISION) and (
            normalized in scope_ids(item.text if not item.verbatim else "", item.scope)
            or paths_match(item.paths, paths)
        ):
            if item.record_id in seen_ids:
                skipped = True
            else:
                selected.append(item)
    unmarked = unmarked_kinds(selected)
    matched = {item.record_id for item in selected}
    linked = [
        item for item in items if item.link_role and item.parent_id in matched
        and item.record_id not in matched
    ]
    skipped = skipped or any(item.record_id in seen_ids for item in linked)
    linked = [item for item in linked if item.record_id not in seen_ids]
    selected, extra = split_unmarked(selected + linked)
    # A rationale has nothing to explain when its decision is only counted.
    shown_ids = {item.record_id for item in extra if not item.link_role}
    extra = [item for item in extra
             if not item.link_role or item.parent_id in shown_ids]
    if not selected and not extra and (skipped or not unmarked):
        # Every row was seen before, or none matched the step.
        return StepBrief(unmarked=len(unmarked))
    anchors = {item.record_id for item in selected}
    selected = [
        replace(item, parent_id="", link_role="")
        if item.link_role and item.parent_id not in anchors else item
        for item in selected
    ]

    def order(item: _Item) -> tuple:
        rank = (_PRIORITY.index(item.kind) if item.kind in _PRIORITY
                else len(_PRIORITY))
        return rank, item.session_ord, item.turn, item.record_id

    text, chosen, tail = _fit_step(
        place_linked(sorted(selected, key=order)), step, budget, unit)

    def assemble(rows: Sequence[_Item], note: str) -> str:
        return _render_step(
            [*chosen, *rows], step, f"{tail}\n{note}" if tail else note)

    if unmarked:
        notes = (unmarked_note(unmarked, "for this step"),
                 unmarked_note_short(len(unmarked)))
        added, rows = fit_leftover(
            sorted(extra, key=order), notes, assemble, budget, unit)
        text = added or text
        chosen = chosen + rows
    return StepBrief(
        text, tuple(item.record_id for item in chosen),
        _omitted(selected + extra, chosen), len(unmarked))


def _omitted(items: Sequence[_Item], chosen: Sequence[_Item]) -> tuple[str, ...]:
    return tuple(sorted({item.record_id for item in items}
                        - {item.record_id for item in chosen}))


def _render_step(shown: Sequence[_Item], step: str, tail: str) -> str:
    body = render_brief(shown, _PRIORITY, _TITLES, (), tail)
    if not body:
        return ""
    return normalize_newlines(
        f"<<<ctxpack-step v1>>>\nstep {step}\n---\n"
        f"{body}<<<end ctxpack-step>>>\n")


def _fit_step(items: list[_Item], step: str, budget: int,
              unit: str) -> tuple[str, list[_Item], str]:
    """The text for ``items``, the rows in it, and the tail it ends with."""
    def render(shown: list[_Item], tail: str = "") -> str:
        return _render_step(shown, step, tail)

    def choose(tail: str = "") -> list[_Item]:
        return _take(items, lambda shown: (render(shown, tail), {}, {}),
                     budget, unit, require_parent=True)

    shown = choose()
    dropped = _omitted(items, shown)
    constraints = {item.record_id for item in shown if item.kind == "constraints"}
    # Reserve room for the complete manifest when possible. Each pass can
    # only add omitted IDs, so the loop is bounded by the candidate count.
    while dropped:
        tail = "Omitted ids: " + ",".join(dropped) + "."
        if count_budget(render([], tail), unit) > budget:
            break
        candidate = choose(tail)
        updated = _omitted(items, candidate)
        if constraints.intersection(updated) and any(
            item.kind == "decisions" for item in candidate
        ):
            break
        if updated == dropped:
            return render(candidate, tail), candidate, tail
        # A different greedy selection can fit after an earlier row drops.
        # If it reclaims any ID, keep the original complete body and use
        # the space available for a bounded manifest below.
        if not set(dropped).issubset(updated):
            break
        dropped = updated
    dropped = _omitted(items, shown)
    # Measure space in characters, including the wrapper and the newline
    # that separates a manifest from the body.
    cap = budget * 4 if unit == "tokens" else budget
    room = cap - len(render(shown, "x")) + 1
    tail = id_line(dropped, room)
    return render(shown, tail), shown, tail
