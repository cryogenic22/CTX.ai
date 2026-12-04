"""Render linked rationale and rejected lines under their anchor.

``place_linked`` pulls those rows to sit just after the anchor so the
fitter considers them while the anchor is still in view. Rendering
then indents them under that anchor. A rejected line whose anchor was
not shown stays in the dead-end section.
"""

from __future__ import annotations

from typing import Sequence


def nested_away(item, shown_ids: set[str]) -> bool:
    """True when this row is drawn under its anchor, not in its section."""
    if item.link_role == "rationale":
        return True
    return item.link_role == "rejected" and item.parent_id in shown_ids


def child_lines(parent_id: str, shown: Sequence) -> list[str]:
    """Rationale first, then rejected, each sorted by fact id."""
    kids = [
        item for item in shown
        if item.parent_id == parent_id and item.link_role
    ]
    kids.sort(key=lambda item: (
        0 if item.link_role == "rationale" else 1, item.record_id))
    return [f"  - {item.text}" for item in kids]


def _bullet(item) -> str:
    body = item.text
    if item.kind == "context" or body.startswith(("- ", "_")):
        return body
    return f"- {body}"


def place_linked(items: Sequence) -> list:
    """Anchors, then their children. Orphans keep a later slot."""
    grouped: dict[str, list] = {}
    for item in items:
        if item.link_role and item.parent_id:
            grouped.setdefault(item.parent_id, []).append(item)
    for kids in grouped.values():
        kids.sort(key=lambda item: (
            0 if item.link_role == "rationale" else 1, item.record_id))
    emitted: set[int] = set()
    ordered: list = []

    def emit(item) -> None:
        key = id(item)
        if key in emitted:
            return
        emitted.add(key)
        ordered.append(item)

    for item in items:
        if item.link_role and item.parent_id:
            continue
        emit(item)
        for kid in grouped.get(item.record_id, ()):
            emit(kid)
    for item in items:
        emit(item)
    return ordered


def _body_lines(visible: Sequence, shown: Sequence) -> list[str]:
    lines: list[str] = []
    for item in visible:
        lines.append(_bullet(item))
        if not item.link_role:
            lines.extend(child_lines(item.record_id, shown))
    return lines


def _conflict_lines(group: Sequence, subs: Sequence[tuple[str, str]]) -> list[str]:
    lines: list[str] = []
    for subtype, title in subs:
        sub = [item for item in group if item.subtype == subtype]
        if not sub:
            continue
        if title:
            lines.append(f"## {title}")
        for item in sub:
            lines.append(item.text)
    return lines


def render_brief(
    shown: Sequence, priority: Sequence[str], titles: dict,
    conflict_subs: Sequence[tuple[str, str]], tail: str,
) -> str:
    """Markdown body plus the omission tail."""
    by_kind: dict[str, list] = {name: [] for name in priority}
    for item in shown:
        if item.kind in by_kind:
            by_kind[item.kind].append(item)
    shown_ids = {item.record_id for item in shown}
    lines: list[str] = []
    for kind in priority:
        visible = [
            item for item in by_kind[kind] if not nested_away(item, shown_ids)
        ]
        if not visible:
            continue
        lines.append(f"## {titles[kind]}")
        if kind == "conflicts":
            lines.extend(_conflict_lines(visible, conflict_subs))
        else:
            lines.extend(_body_lines(visible, shown))
        lines.append("")
    body = "\n".join(lines).rstrip("\n")
    if tail:
        body = f"{body}\n{tail}" if body else tail
    if body and not body.endswith("\n"):
        body += "\n"
    return body
