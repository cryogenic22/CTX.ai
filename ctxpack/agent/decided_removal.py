"""Identifiers that a decision itself says to remove.

``STALE_IDENTIFIER`` asks whether a live fact names something that is
gone. A pull request that carries out "delete `pkg/old.py`" makes that
fact name a missing file on purpose. This module reads the decision's
own words and returns the names it orders removed.

A name returned here is no longer checked, so only wording that is
recognised in full counts. The decision must open with an order
(``delete``, ``remove``, ``drop``, ``retire``, or ``rename``/``replace``
for the old name only) or with ``use``, ``adopt`` or ``add`` and a name,
joined to such an order. After the name comes the end, "now", "in this
release", another clause of these forms, or one of a few fixed endings:
"in favour of" and a name, or a listed reason ("because nothing calls
it"). There is no free text anywhere. Anything else, in any sentence of
the decision, returns nothing, so the check still fires.
"""

from __future__ import annotations

import re
from collections.abc import Callable

# A masked name is NUL, its number, then NUL, or \x01 when it looks like a file.
_NAME = "\x00\\d+[\x00\x01]"
# Words that may stand between the verb and the name without changing
# what is removed. "remove calls to X" does not remove X.
_FILLER = (
    r"(?:(?:the|a|an|our|both|whole|entire|existing|unused|old|new|legacy|dead|"
    r"deprecated|obsolete|stale|redundant|file|files|module|modules|function|"
    r"functions|helper|helpers|class|classes|script|scripts|method|methods|"
    r"symbol|constant|flag|wrapper|shim|test|tests|hook|command|option|"
    r"package|directory)\s+){0,4}")
# Only nouns that say what the name is. "delete X tests" keeps X, and
# "delete the pkg/x.py helper" may mean one function in that file.
_ITEM = (
    rf"{_FILLER}{_NAME}(?:\s+(?:file|module|script|package|directory)\b"
    "|(?<=\x00)\\s+(?:function|helper|class|method|symbol|constant)\\b)?")
_LIST = rf"{_ITEM}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+){_ITEM})*"
_CLAUSE = re.compile(
    rf"(?:delete|remove|drop|retire)\s+(?P<gone>{_LIST})"
    rf"|(?:rename|replace)\s+(?P<old>{_ITEM})\s+(?:to|with|by)\s+(?P<new>{_ITEM})"
    rf"|(?:use|adopt|add|keep)\s+(?P<kept>{_LIST})(?:\s+instead\b)?")
_LEAD = re.compile(r"(?:we\s+)?(?:(?:will|should|must)\s+)?")
_NOW = re.compile(
    r"\s+(?:now(?!\s+that\b)|entirely|completely|altogether|"
    r"in this (?:release|change|commit|branch|pr|pull request))\b")
_JOIN = re.compile(r"(?:\s*,\s*(?:(?:and then|and|but|then)\s+)?|\s+(?:and then|and|then)\s+)")
# The fixed endings. Free text here has let postponed and partial removals
# through twice ("in favour of Y next year"), so a new form is listed whole.
_WHY = (
    r"(?:(?:nothing|nobody|no one|only the tests) "
    r"(?:calls?|uses?|imports?|needs?|reads?) (?:it|them)"
    r"|(?:it is|it's|they are) (?:unused|dead|obsolete|redundant|"
    r"(?:not|no longer) used(?: by anything)?))(?: any ?more)?")
_REASON = re.compile(
    r"(?:\s*,|\s+[-\u2013\u2014]+)?\s+"
    rf"(?:(?P<why>{_WHY})"
    rf"|(?:because|since|now that) (?:{_WHY}|(?P<working>{_ITEM}) works|it reads better)"
    rf"|in favou?r of (?P<successor>{_ITEM}))")
_SPARED = re.compile(
    rf"(?:do not|don't|never|must not|cannot)\s+(?:delete|remove|drop|retire|rename|replace)\s+({_LIST})")
_MARKER = re.compile(r"^[\s>*_-]*decision[*_]*\s*:[\s*_]*")
_SENTENCE = re.compile(r"[.;!](?=\s|$)|\n")


def _anything(name: str) -> bool:
    return True


def decided_removals(
    text: str, name_pattern: re.Pattern[str],
    present: Callable[[str], bool] = _anything,
) -> frozenset[str]:
    """Names in decision ``text`` that the decision orders removed.

    ``name_pattern`` finds a name; its first non-empty group is the name
    without quoting. A name that the same decision also keeps or uses is
    not returned. Nothing is when a name it keeps, or puts in the place of
    the old one, is not ``present``:
    "rename X to Y" is not carried out by deleting X alone.
    """
    names, clauses = _clauses(text, name_pattern)
    removed: set[str] = set()
    kept: set[str] = set()
    for clause in clauses:
        read = _read(clause)
        if read is None:
            return frozenset()
        removed.update(names[number] for number in _indexes(read[0]))
        kept.update(names[number] for number in _indexes(read[1]))
    if not all(present(name) for name in sorted(kept)):
        return frozenset()
    return frozenset(removed - kept)


def _clauses(text: str, name_pattern: re.Pattern[str]) -> tuple[list[str], list[str]]:
    """The names in ``text``, and its sentences with each name masked."""
    names: list[str] = []

    def mask(match: re.Match[str]) -> str:
        name = next((group for group in match.groups() if group), match.group(0))
        names.append(name)
        end = "\x01" if "/" in name or "." in name else "\x00"
        return f"\x00{len(names) - 1}{end}"

    clauses = [
        " ".join(sentence.casefold().replace("\u2019", "'").split())
        for sentence in _SENTENCE.split(name_pattern.sub(mask, text))]
    clauses[0] = _MARKER.sub("", clauses[0])
    return names, [clause for clause in clauses if clause]


def _read(clause: str) -> tuple[str, str] | None:
    """The removed and the kept part of a sentence, or None when any of it is unknown."""
    why = _REASON.fullmatch(f" {clause}")
    if why and why.group("why"):
        return "", ""
    spared = _SPARED.fullmatch(clause)
    if spared:
        return "", spared.group(1)
    gone = kept = ""
    lead = _LEAD.match(clause)
    at = lead.end() if lead else 0
    while True:
        match = _CLAUSE.match(clause, at)
        if match is None:
            return None
        gone += match.group("gone") or match.group("old") or ""
        kept += match.group("kept") or match.group("new") or ""
        now = _NOW.match(clause, match.end())
        at = now.end() if now else match.end()
        if at == len(clause):
            return gone, kept
        reason = _REASON.fullmatch(clause, at)
        if reason:
            return gone, kept + (reason.group("successor") or reason.group("working") or "")
        join = _JOIN.match(clause, at)
        if join is None:
            return None
        at = join.end()


def _indexes(text: str) -> frozenset[int]:
    return frozenset(int(index) for index in re.findall("\x00(\\d+)[\x00\x01]", text))
