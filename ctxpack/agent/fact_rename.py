"""Which new fact id a statement got when its session was read again.

A fact id is a hash of kind and text. A newer version of ctxpack can read the
same transcript to another text or kind, and the ``Supersedes:`` and
``Retracted:`` lines that name the old id then name nothing. The checkpoint
that replaces the text of a session compares it with the text it replaces and
records the change in its journal row, as ``renamed``::

    {"fact_id": "<old id>", "now": "<new id>"}
    {"fact_id": "<old id>", "maybe": ["<new id>", ...]}

Only ids are recorded, never text. ``maybe`` says that no match is certain,
and the readers then say so instead of guessing. Where the replaced text is
lost, the old ids come from what outlasts it, and no match is certain.
:meth:`ctxpack.agent.fact_order.FactOrder.renamed` is the one place that reads
these items.

A statement is the same when the old and the new row name the same turn and
their texts agree. Three differences are allowed, all of them changes that the
parser or the redaction made: Markdown and list marks, an old text that stops
at a full stop where the new one goes on, and a secret that only one of the two
masks. The match counts only when it is one to one within the session.
"""

from __future__ import annotations

import re
from collections import Counter
from types import MappingProxyType
from typing import Any, Collection, Container, Iterable, Mapping, Sequence

from ..core.redaction import _MARKED

_ID = re.compile(r"[0-9a-f]{16}")
_LIST_MARK = re.compile(r"^(?:[-•]|\d+[.)])\s+")
_MARKDOWN = str.maketrans("", "", "*_`#>")
_STOP = re.compile(r"[.!?](?=\s)")

Now = tuple[bool, tuple[str, ...]]  # is it certain, and the new ids


def _bare(text: str) -> str:
    """The words of a statement, without Markdown, a list mark, or the kind of
    secret that a mask names."""
    text = _MARKED.sub("[REDACTED:any]", text).translate(_MARKDOWN)
    return _LIST_MARK.sub("", " ".join(text.split()))


def _unmasks(masked: str, clear: str) -> bool:
    """True when ``clear`` is ``masked`` with one word, or part of one, in the
    place of each mask."""
    first, *rest = _MARKED.split(masked)
    if not clear.startswith(first):
        return False
    at = len(first)
    for index, part in enumerate(rest):
        if index == len(rest) - 1:
            found = len(clear) - len(part) if clear.endswith(part) else -1
        else:
            found = clear.find(part, at + 1)
        if found <= at or any(map(str.isspace, clear[at:found])):
            return False
        at = found + len(part)
    return at == len(clear)


def _agree(old: str, new: str) -> tuple[bool, bool]:
    """Do two texts state the same thing, and does the new one mask a secret
    that the old one shows?"""
    old, new = _bare(old), _bare(new)
    ends = [len(new)]
    if old.endswith((".", "!", "?")):
        ends += [match.end() for match in _STOP.finditer(new)]
    heads = [new[:end] for end in ends]
    if old in heads or any(_unmasks(old, head) for head in heads):
        return True, False
    return any(_unmasks(head, old) for head in heads), True


def _turns(row: Mapping[str, Any]) -> set[int]:
    return {row["turn"], *row["mentions"]}


def renamed_facts(
    before: Sequence[Mapping[str, Any]],
    after: Sequence[Mapping[str, Any]],
    kinds: Container[str],
    named: Collection[str],
    *,
    sure: bool = True,
    lost: Mapping[str, int] = MappingProxyType({}),
) -> list[dict[str, Any]]:
    """The ``renamed`` items of a journal row: old ids that ``after`` lacks.

    ``before`` and ``after`` are the records of one session. ``named`` holds
    the ids that some withdrawal names. The hash of a text that showed a secret
    could be used to test guesses, and the new text no longer gives it, so such
    an id is recorded only when the ledger names it already. So is one that
    matches nothing: nothing asks for the others. ``sure`` is False when
    ``before`` may not be what the last checkpoint wrote: then no match is
    certain. ``lost`` holds ids of the session whose text is gone, each with
    its turn. Such an id may be any new fact of that turn.
    """
    kept = {row["fact_id"] for row in after}
    held = {*lost, *(row["fact_id"] for row in before)}
    fresh = [row for row in after
             if row["kind"] in kinds and row["fact_id"] not in held]
    matches: dict[str, set[str]] = {}
    secret: set[str] = set()
    for old in before:
        fid = old["fact_id"]
        if old["kind"] not in kinds or not fid or fid in kept:
            continue
        found = matches.setdefault(fid, set())
        for new in fresh:
            if _turns(old).isdisjoint(_turns(new)):
                continue
            same, shown = _agree(old["text"], new["text"])
            if same:
                found.add(new["fact_id"])
                if shown:
                    secret.add(fid)
    for fid in named:
        if fid in lost and fid not in kept and fid not in matches:
            matches[fid] = {new["fact_id"] for new in fresh
                            if lost[fid] in _turns(new)}
    claimed = Counter(new_id for found in matches.values() for new_id in found)
    return [
        {"fact_id": fid, "now": min(found)}
        if sure and len(found) == 1 and claimed[min(found)] == 1
        else {"fact_id": fid, "maybe": sorted(found)}
        for fid, found in sorted(matches.items())
        if fid in named or (found and fid not in secret)]


def fold_renames(items: Iterable[Mapping[str, Any]]) -> dict[str, Now]:
    """Old id to what it is now, over the items of one session in order. A
    later rename carries the earlier ones along. An odd item is left out."""
    now: dict[str, Now] = {}
    for item in items:
        old, sure = item.get("fact_id"), "now" in item
        new = [item["now"]] if sure else item.get("maybe")
        if not isinstance(new, list) or not all(
                isinstance(fid, str) and _ID.fullmatch(fid)
                for fid in (old, *new)):
            continue
        for key, (certain, ids) in now.items():
            if old in ids:
                now[key] = (certain and sure,
                            tuple(sorted({*ids, *new} - {old})))
        now[str(old)] = sure, tuple(sorted(set(new)))
    # An id that was read back to its first form means itself again.
    return {key: value for key, value in now.items() if key not in value[1]}
