"""Resolve fact ids to ledger section names for session recall.

``ctxpack session why <id>`` already matches a FACT-ID value. This
module lets ``session_recall`` hydrate the same id, or a
comma-separated list of ids, without a new tool.
"""

from __future__ import annotations

import re
from typing import Callable, Optional, Sequence

from ..core.model import CTXDocument, KeyValue, Section

_ID_RE = re.compile(r"^[0-9a-f]{16}$|^[0-9a-f]{64}$")
_LIST_RE = re.compile(
    r"^(?:[0-9a-f]{16}|[0-9a-f]{64})"
    r"(?:,(?:[0-9a-f]{16}|[0-9a-f]{64}))*$"
)


def split_fact_ids(text: str) -> Optional[tuple[str, ...]]:
    """Comma-separated fact ids, or None when ``text`` is not an id list."""
    raw = " ".join((text or "").split()).lower().replace(" ", "")
    if not raw or _LIST_RE.fullmatch(raw) is None:
        return None
    parts = tuple(part for part in raw.split(",") if part)
    if not parts or any(_ID_RE.fullmatch(part) is None for part in parts):
        return None
    return parts


def sections_for_fact_ids(doc: CTXDocument, ids: Sequence[str]) -> list[str]:
    """Section names for ``ids``, in request order, first section wins."""
    order = {fid: index for index, fid in enumerate(ids)}
    found: list[tuple[int, str]] = []
    seen: set[str] = set()
    for elem in doc.body:
        if not isinstance(elem, Section):
            continue
        for child in elem.children:
            if not isinstance(child, KeyValue):
                continue
            if child.key.upper() != "FACT-ID":
                continue
            fid = child.value.strip().lower()
            if fid not in order or fid in seen:
                continue
            seen.add(fid)
            found.append((order[fid], elem.name))
    found.sort()
    return [name for _, name in found]


def fact_id_names(
    doc: CTXDocument, section: str, query: str,
    renamed: Callable[[str], Sequence[str]] = lambda fid: (),
) -> Optional[list[str]]:
    """Section names when the active recall key is a fact-id list.

    ``None`` means the key is an ordinary section name or query, and
    the caller keeps its previous path. An empty list means the key
    was ids and none are in this document. ``renamed`` gives the ids that took
    the place of an older one.
    """
    active = section.strip() if section and section.strip() else (query or "")
    ids = split_fact_ids(active)
    if ids is None:
        return None
    return sections_for_fact_ids(doc, list(dict.fromkeys(
        fid for old in ids for fid in (old, *renamed(old)))))
